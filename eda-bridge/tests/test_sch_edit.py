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


def nc_request(**over):
    return dict({"designator": "U1", "pin": "2", "flagId": "u1p2", "line": [10, 10, 50, 10, 50, 0], "net": None},
                **over)


class NoConnectToWire(unittest.TestCase):
    def build(self, s=None, **over):
        request = sch_edit.prepare_nc_wire(None, nc_request(**over))
        built = sch_edit.build_nc_wire(s or state(), request)
        sheet_edit.validate_steps(built["steps"])
        return built

    def refuse(self, why, s=None, **over):
        with self.assertRaisesRegex(ValueError, why):
            self.build(s, **over)

    def test_nc_wire_one_plan_two_steps(self):
        built = self.build()
        flag, wire = built["steps"]
        self.assertEqual(flag, {"op": "pin.noConnect", "id": "u1p2", "component": "u1", "ref": "U1", "number": "2",
                                "before": state()["pinRows"]["u1"][1], "set": {"noConnected": False}})
        self.assertEqual(wire, {"op": "wire.create", "line": [10, 10, 50, 10, 50, 0], "net": None,
                                "allowContacts": [[50, 0]]})
        # The flagged pin must join the target: the lowest netted pin on the target wire.
        self.assertEqual(built["expect"], {"pins": {'["U1","2"]': {"sameAs": '["R1","1"]'}}, "groups": [],
                                           "unchanged": "all-other"})
        review = built["review"]
        self.assertEqual((review["flagId"], review["pin"], review["target"]["point"]), ("u1p2", "2", [50, 0]))
        self.assertEqual(review["target"]["wires"], ["w1"])
        # Netted pin target (no wire at the end) and CLI floats normalised to the native integers.
        args = argparse.Namespace(designator="U1", pin="2", flag_id="u1p2", line=[10.0, 10.0, 90.0, 10.0, 90.0, 0.5],
                                  net=None)
        request = sch_edit.prepare_nc_wire(None, sch_edit.request_from_nc_wire(args))
        self.assertEqual(request["line"], [10, 10, 90, 10, 90, 0.5])
        self.assertEqual(sch_edit.prepare_nc_wire(None, request), request)  # idempotent for regeneration
        s = state()
        s["pinRows"]["r1"][1].update(X=130, Y=10)
        s["pins"]['["R1","2"]'] = "VREF"
        built = self.build(s, line=[10, 10, 130, 10])
        self.assertEqual(built["expect"]["pins"], {'["U1","2"]': {"sameAs": '["R1","2"]'}})
        self.assertEqual(built["review"]["target"]["terminals"], ['["R1","2"]'])
        # A name for an unnamed target must be new; a named target keeps its own name.
        self.assertEqual(self.build(net="NEW")["steps"][1]["net"], "NEW")
        s = state()
        s["pins"]['["R1","2"]'] = "GND"
        self.refuse("already exists elsewhere", s, net="GND")
        s = state()
        s["wires"]["w1"]["Net"] = "SIG"
        self.assertEqual(self.build(s, net="SIG")["steps"][1]["net"], "SIG")
        self.refuse("conflicts", s, net="VREF")

    def test_nc_wire_rejects_stale_or_missing_flag(self):
        self.refuse("stale or missing flag", flagId="u1p9")
        s = state()
        s["pinRows"]["u1"][1]["NoConnected"] = False
        self.refuse("stale or missing flag", s)
        self.refuse("pin row missing", pin="9")
        s = state()
        s["components"]["u2"] = dict(s["components"]["u1"], PrimitiveId="u2")
        s["pinRows"]["u2"] = []
        self.refuse("not unique", s)
        self.refuse("not unique", designator="U8")

    def test_nc_wire_rejects_unknown_nc_state(self):
        for value in (None, "true", 1, ...):
            s = state()
            if value is ...:
                del s["pinRows"]["u1"][1]["NoConnected"]
            else:
                s["pinRows"]["u1"][1]["NoConnected"] = value
            s["coverage"]["nc"] = "partial"
            with self.assertRaisesRegex(ValueError, 'stale or missing flag.*"unknown"', msg=repr(value)):
                self.build(s)
        s = state()
        s["coverage"]["pinRows"] = "partial"
        self.refuse("pin rows incomplete", s)

    def test_nc_wire_rejects_mismatched_pin(self):
        self.refuse("mismatched pin", line=[10, 20, 50, 20, 50, 0])
        self.refuse("mismatched pin", line=[50, 10, 10, 10])
        self.refuse("non-orthogonal", line=[10, 10, 50, 0])
        self.refuse("non-orthogonal", line=[10, 10, 10, 10, 50, 10, 50, 0])

    def test_nc_wire_rejects_dangling_target(self):
        self.refuse("dangling target", line=[10, 10, 60, 10])               # empty space
        self.refuse("dangling target", line=[10, 10, 30, 10, 30, 0])        # inside a wire segment
        self.refuse("dangling target", line=[10, 10, 110, 10, 110, 0])      # pin without a net
        s = state()
        s["wires"]["w2"] = {"PrimitiveId": "w2", "Net": "", "Line": [200, 0, 240, 0]}
        self.refuse("reaches no netted pin", s, line=[10, 10, 200, 10, 200, 0])  # wire reaching no pin or net

    def test_nc_wire_rejects_unintended_contact(self):
        self.refuse("unintended contact", line=[10, 10, 10, -10, 50, -10, 50, 0])  # passes pin U1.1 at (10,0)
        s = state()
        s["wires"]["w2"] = {"PrimitiveId": "w2", "Net": "", "Line": [50, 10, 70, 10]}
        self.refuse("unintended contact", s)                                # vertex on another wire
        s = state()
        s["wires"]["w2"] = {"PrimitiveId": "w2", "Net": "", "Line": [30, 10, 30, 30]}
        self.refuse("unintended contact", s)                                # wire end on the path
        self.refuse("unintended contact", line=[10, 10, 40, 10, 20, 10, 20, 0, 50, 0])  # doubles back
        s = state()
        s["components"]["f1"] = {"PrimitiveId": "f1", "ComponentType": "netflag", "Net": "GND", "X": 30, "Y": 10}
        self.refuse("unintended contact", s)                                # net flag on the path
        # An interior crossing is allowed and recorded for review.
        s = state()
        s["wires"]["w2"] = {"PrimitiveId": "w2", "Net": "", "Line": [30, 5, 30, 15]}
        self.assertEqual(self.build(s)["review"]["crossingsWithoutJunction"], [[30, 10]])

    def test_nc_wire_partial_completion_reports_recovery(self):
        plan = {"request": nc_request()}
        row = lambda i, op, status, **kw: dict({"index": i, "op": op, "id": None, "status": status}, **kw)
        cases = [
            (["completed", "completed"], "verified", "converted"),
            (["completed", "unattempted"], "incomplete", "flag_removed_wire_failed"),
            (["completed", "uncertain"], "incomplete", "uncertain"),
            (["uncertain", "unattempted"], "incomplete", "uncertain"),
            (["unattempted", "unattempted"], "not_run", "unchanged"),
            (["completed", "completed"], "failed", "uncertain"),
        ]
        for (flag, wire), verdict, expected in cases:
            rows = [row(0, "pin.noConnect", flag), row(1, "wire.create", wire)]
            if wire == "unattempted" and flag == "completed":
                rows[1]["error"] = "unintended contact at 50,0 with wire w1"
            item = sch_edit.interpret_nc_wire(plan, rows, {"state": verdict})
            self.assertEqual((item["flagRemoval"], item["wiring"], item["state"]), (flag, wire, expected))
            if expected == "converted":
                self.assertNotIn("recovery", item)
            else:
                self.assertEqual(item["recovery"][0], "Do not retry automatically.")
                self.assertIn("CHECKFLOATPIN", item["recovery"][1])
        item = sch_edit.interpret_nc_wire(plan, [row(0, "pin.noConnect", "completed"),
                                                 row(1, "wire.create", "unattempted", error="boom")], {})
        self.assertEqual(item["errors"], {"wiring": "boom"})

    def test_other_flagged_pins_untouched(self):
        built = self.build()
        self.assertEqual(built["review"]["otherFlaggedPinsUntouched"], ["u1p3"])
        # Only the planned pin is targeted; every other row is guarded by the all-other expectation.
        self.assertEqual([s.get("id") for s in built["steps"]], ["u1p2", None])
        self.assertEqual(built["expect"]["unchanged"], "all-other")
        after = copy.deepcopy(state())
        after["pinRows"]["u1"][1]["NoConnected"] = False
        after["pinRows"]["u1"][2]["NoConnected"] = False  # an unplanned flag removal
        after["wires"]["wire1"] = {"PrimitiveId": "wire1", "Net": "", "Line": [10, 10, 50, 10, 50, 10, 50, 0]}
        after["pins"]['["U1","2"]'] = "$1N1"
        plan = {"edit": "nc-wire", "steps": built["steps"], "expect": built["expect"], "expected": state()["context"],
                "baseline": {k: state()[k] for k in sheet_edit.BASELINE}}
        verdict = sheet_edit.verify_state(plan, after)
        self.assertEqual(verdict["state"], "failed")
        self.assertIn("other pins of u1 changed", verdict["issues"])
        after["pinRows"]["u1"][2]["NoConnected"] = True
        self.assertEqual(sheet_edit.verify_state(plan, after)["state"], "verified")


if __name__ == "__main__":
    unittest.main()
