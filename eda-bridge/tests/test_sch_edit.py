"""EB-004 text replacement and EB-002 No Connect to wire planners. Synthetic data only."""
import argparse
import copy
import unittest

import sch_edit
import sheet_edit

TEXT = {"PrimitiveId": "t1", "Content": "Prüfpunkt Ω\nzweite Zeile", "X": 40, "Y": 60, "Rotation": 90,
        "TextColor": "#112233", "FontName": "Synthetic Sans", "FontSize": 12, "Bold": True, "Italic": True,
        "UnderLine": False, "AlignMode": 4}


def state():
    """A synthetic sheet state shaped like the extension's sheet_state reply."""
    return {
        "context": {"project": "proj", "pcb": "page1", "type": 1, "tab": "page1@proj", "session": "s1"},
        "components": {"u1": {"PrimitiveId": "u1", "ComponentType": "part", "Designator": "U1", "X": 0, "Y": 0},
                       "r1": {"PrimitiveId": "r1", "ComponentType": "part", "Designator": "R1", "X": 100, "Y": 0}},
        "wires": {"w1": {"PrimitiveId": "w1", "Net": "", "Line": [10, 0, 50, 0, 50, 0, 90, 0]}},
        "pins": {'["U1","1"]': "$1N1", '["U1","2"]': "", '["U1","3"]': "", '["U1","4"]': "",
                 '["R1","1"]': "$1N1", '["R1","2"]': ""},
        "pinRows": {
            "u1": [{"PrimitiveId": "u1p1", "PinNumber": "1", "X": 10, "Y": 0, "NoConnected": False},
                   {"PrimitiveId": "u1p2", "PinNumber": "2", "X": 10, "Y": 10, "NoConnected": True},
                   {"PrimitiveId": "u1p3", "PinNumber": "3", "X": 10, "Y": 20, "NoConnected": True},
                   {"PrimitiveId": "u1p4", "PinNumber": "4", "X": 10, "Y": 30, "NoConnected": False}],
            "r1": [{"PrimitiveId": "r1p1", "PinNumber": "1", "X": 90, "Y": 0, "NoConnected": False},
                   {"PrimitiveId": "r1p2", "PinNumber": "2", "X": 110, "Y": 0, "NoConnected": False}]},
        "texts": {"t1": dict(TEXT)},
        "coverage": {"texts": "complete", "pinRows": "complete", "nc": "complete"},
    }


def text_request(**over):
    return dict({"page": "page1", "textId": "t1", "expect": TEXT["Content"], "new": "Neu ✓\nZeile 2\n"}, **over)


class TextReplace(unittest.TestCase):
    def build(self, s=None, **over):
        request = sch_edit.prepare_text_replace(None, text_request(**over))
        built = sch_edit.build_text_replace(s or state(), request)
        sheet_edit.validate_steps(built["steps"])
        return built

    def test_text_replace_plan_preserves_style_fields(self):
        built = self.build()
        self.assertEqual(len(built["steps"]), 1)
        step = built["steps"][0]
        self.assertEqual(set(step), sheet_edit.STEP_FIELDS["text.modify"])
        self.assertEqual(step["before"], TEXT)  # every native field is part of the stale guard
        self.assertEqual(step["set"], {"content": "Neu ✓\nZeile 2\n"})
        self.assertEqual(built["expect"], {"pins": {}, "groups": [], "unchanged": "all-other"})
        review = built["review"]
        self.assertEqual(review["before"], {"content": TEXT["Content"], "x": 40, "y": 60, "rotation": 90,
                                            "style": {"color": "#112233", "font": "Synthetic Sans", "size": 12,
                                                      "bold": True, "italic": True, "underline": False,
                                                      "align": 4}})
        self.assertEqual(review["after"], {"content": "Neu ✓\nZeile 2\n"})
        self.assertEqual((review["page"], review["textId"]), ("page1", "t1"))
        # The readback the verifier expects changes only Content.
        expected = dict(step["before"], Content=step["set"]["content"])
        self.assertEqual({k for k in TEXT if TEXT[k] != expected[k]}, {"Content"})

    def test_text_replace_rejects_stale_prior_text(self):
        with self.assertRaisesRegex(ValueError, "stale prior text"):
            self.build(expect="Prüfpunkt Ω")
        s = state()
        s["texts"]["t1"]["Content"] = "edited elsewhere"
        with self.assertRaisesRegex(ValueError, "stale prior text"):
            self.build(s)
        refusals = [({"page": "page2"}, "not the active"), ({"textId": "t9"}, "not found"),
                    ({"new": TEXT["Content"]}, "equals"), ({"new": "a\x00b"}, "NUL"), ({"new": 5}, "string")]
        for over, why in refusals:
            with self.assertRaisesRegex(ValueError, why, msg=str(over)):
                self.build(**over)
        s = state()
        s["coverage"]["texts"] = "unavailable"
        with self.assertRaisesRegex(ValueError, "could not be read"):
            self.build(s)
        with self.assertRaisesRegex(ValueError, "exactly"):
            sch_edit.prepare_text_replace(None, dict(text_request(), extra=1))

    def test_text_replace_unicode_multiline_roundtrip(self):
        for new in ("Ω ✓ 中文\r\nline 2", "  padded \n\n", "plain"):
            request = sch_edit.prepare_text_replace(None, text_request(new=new))
            self.assertEqual(sch_edit.prepare_text_replace(None, request), request)  # idempotent
            built = sch_edit.build_text_replace(state(), request)
            self.assertEqual(built["steps"][0]["set"]["content"], new)  # verbatim, never stripped
        # CLI files are read as UTF-8 (BOM tolerated) without stripping.
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "new.txt")
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                f.write("Ω line\nsecond\n")
            args = argparse.Namespace(page="page1", text_id="t1", expect="x", expect_file=None, new=None,
                                      new_file=path)
            self.assertEqual(sch_edit.request_from_text_replace(args)["new"], "Ω line\nsecond\n")
        # Interpretation: preserved only when the step completed and the readback verified.
        plan = {"request": text_request(new="Ω\nx")}
        done = [{"index": 0, "op": "text.modify", "id": "t1", "status": "completed"}]
        self.assertEqual(sch_edit.interpret_text_replace(plan, done, {"state": "verified"}),
                         {"textReplaced": True, "unicodePreserved": True, "multilinePreserved": True,
                          "state": "replaced"})
        self.assertEqual(sch_edit.interpret_text_replace(plan, done, {"state": "incomplete"})["unicodePreserved"],
                         "unknown")
        failed = [dict(done[0], status="uncertain", error="text readback mismatch")]
        item = sch_edit.interpret_text_replace(plan, failed, {"state": "failed"})
        self.assertEqual((item["textReplaced"], item["state"]), ("unknown", "uncertain"))
        self.assertIn("Do not retry automatically.", item["recovery"])
        plain = sch_edit.interpret_text_replace({"request": text_request(new="plain")}, done, {"state": "verified"})
        self.assertEqual(plain["unicodePreserved"], "not_applicable")


if __name__ == "__main__":
    unittest.main()
