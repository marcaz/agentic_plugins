"""Footprint resolution, layer coverage, clone preview and guarded binding (EB-006, EB-012).

All IDs, names and coordinates are invented. No live editor is used.
"""
import json
import unittest

import footprints as f

CTX = {"project": "proj", "pcb": "page1", "type": 1, "tab": "page1@proj", "session": "s1"}


def rec(kind, rid, body, ticket=1):
    return json.dumps({"type": kind, "ticket": ticket, "id": rid}) + "||" + ("" if body is None else json.dumps(body)) + "|"


def pad_body(num, x, y, radius=10, mask=2.0, paste=0, layer=1, **extra):
    body = {"layerId": layer, "num": num, "centerX": x, "centerY": y, "padAngle": 0, "hole": None,
            "defaultPad": {"padType": "RECT", "width": 20, "height": 30, "radius": radius}, "specialPad": [],
            "topSolderExpansion": mask, "bottomSolderExpansion": mask, "topPasteExpansion": paste,
            "bottomPasteExpansion": paste}
    body.update(extra)
    return body


def square(x1, y1, x2, y2):
    return [[x1, y1, "L", x2, y1, x2, y2, x1, y2, x1, y1]]


def source(uuid="fpa", pads=None, drawings=None):
    lines = [rec("DOCHEAD", None, {"docType": "FOOTPRINT", "uuid": uuid}),
             rec("META", "META", {"title": "SYNTH"}),
             rec("DOCHEAD", None, {"docType": "FOOTPRINT", "uuid": uuid})]
    for n, name in ((1, "TOP"), (3, "TOP_SILK"), (5, "TOP_SOLDER_MASK"), (7, "TOP_PASTE_MASK"), (49, "COMPONENT_MARKING")):
        lines.append(rec("LAYER", json.dumps(["LAYER", n]), {"layerType": name}))
    if pads is None:
        pads = [("p1", pad_body("1", -50, 0)), ("p2", pad_body("2", 0, 0)), ("p3", pad_body("3", 50, 0))]
    lines += [rec("PAD", rid, body) for rid, body in pads]
    if drawings is None:
        drawings = [
            ("m1", "FILL", {"layerId": 5, "path": square(-65, -20, 15, 20)}),  # shared opening over pads 1 and 2
            ("m2", "FILL", {"layerId": 5, "path": square(38, -18, 62, 18)}),
            ("a1", "FILL", {"layerId": 7, "path": square(-58, -12, -42, 12)}),
            ("a2", "FILL", {"layerId": 7, "path": square(-8, -12, 8, 12)}),
            ("s1", "POLY", {"layerId": 3, "width": 5, "path": [-70, -40, "L", 70, -40]}),
            ("s2", "POLY", {"layerId": 3, "width": 4, "path": ["CIRCLE", -80, -30, 3]}),
            ("t1", "ATTR", {"layerId": 3, "key": "Designator", "value": "U?", "x": None, "y": None}),
            ("k1", "FILL", {"layerId": 49, "path": [["CIRCLE", 70, 30, 2]]}),
        ]
    lines += [rec(kind, rid, body) for rid, kind, body in drawings]
    return "\n".join(lines) + "\n"


def geometry(uuid="fpa", numbers=("1", "2", "3"), xs=(-50, 0, 50)):
    return {"uuid": uuid, "pads": [{"padId": f"p{n}", "padNumber": n, "shape": "RECT", "type": "SMD", "plated": True,
                                    "x": x, "y": 0, "rotation": 0, "width": 20, "height": 30, "layerIds": [1]}
                                   for n, x in zip(numbers, xs)]}


def ok(value):
    return {"ok": True, "result": value, "error": None, "timeout": False}


def failed(error="boom", timeout=False):
    return {"ok": False, "result": None, "error": error, "timeout": timeout}


class Editor:
    """Synthetic read-only editor. replies[(path, library)] = try_rpc reply."""

    def __init__(self, replies=None, components=None, project_library="projlib-uuid"):
        self.calls = []
        self.replies = dict(replies or {})
        self.components = components if components is not None else [
            {"PrimitiveId": "c1", "Designator": "U1", "Footprint": {"uuid": "fpa", "libraryUuid": "publib"}}]
        self.project_library = project_library

    def rpc(self, op, **kw):
        if op == "info":
            return {"context": CTX}
        raise AssertionError("unexpected rpc " + op)

    def try_rpc(self, op, **kw):
        self.calls.append((op, kw.get("path"), list(kw.get("args") or [])))
        assert op == "call", op
        path, args = kw["path"], kw.get("args") or []
        if path == "sch_PrimitiveComponent.getAll":
            return ok(self.components)
        if path == f.PROJECT_LIBRARY:
            return ok(self.project_library)
        key = (path, args[1] if len(args) > 1 else None)
        if key in self.replies:
            return self.replies[key]
        return ok(None)


def project_editor(extra=None):
    replies = {(f.GEOMETRY, "project"): ok(geometry()), (f.SOURCE, "project"): ok(source())}
    replies.update(extra or {})
    return Editor(replies)


class Resolution(unittest.TestCase):
    def test_project_binding_resolved_and_labelled(self):
        ed = project_editor()
        result = f.inspect(ed.rpc, ed.try_rpc, designator="U1")
        self.assertEqual(result["resolved"], {"source": "project", "libraryUuid": "project"})
        self.assertEqual(result["component"], {"id": "c1", "footprint": {"uuid": "fpa", "libraryUuid": "publib"}})
        self.assertEqual(result["projectLibraryUuid"], "projlib-uuid")
        self.assertEqual(result["candidates"][0], {"source": "project", "libraryUuid": "project", "geometry": "found"})
        self.assertEqual(result["source"], {"read": "complete", "libraryUuid": "project"})
        self.assertIn(("call", f.SOURCE, ["fpa", "project"]), ed.calls)
        self.assertEqual(result["outcome"], "complete", result["coverage"])
        self.assertEqual(result["coverage"]["model3d"], "unknown")

    def test_supplier_candidate_reported_separately(self):
        ed = Editor({(f.GEOMETRY, "project"): ok(None), (f.GEOMETRY, "publib"): ok(geometry()),
                     (f.SOURCE, "publib"): ok(source())})
        result = f.inspect(ed.rpc, ed.try_rpc, designator="U1")
        self.assertEqual([(c["source"], c["libraryUuid"], c["geometry"]) for c in result["candidates"]],
                         [("project", "project", "not_found"), ("supplier-library", "publib", "found")])
        self.assertEqual(result["resolved"], {"source": "supplier-library", "libraryUuid": "publib"})
        # A project hit is still labelled project even when the supplier library has the same footprint.
        both = project_editor({(f.GEOMETRY, "publib"): ok(geometry())})
        result = f.inspect(both.rpc, both.try_rpc, designator="U1")
        self.assertEqual(result["resolved"]["source"], "project")
        self.assertEqual(result["candidates"][1]["geometry"], "found")
        # Neither library has it: unresolved, never an empty footprint.
        none = Editor()
        result = f.inspect(none.rpc, none.try_rpc, footprint="fpa")
        self.assertEqual(result["resolved"]["source"], "unresolved")
        self.assertEqual(result["outcome"], "incomplete")
        self.assertEqual(result["coverage"]["pads"], "unknown")

    def test_project_candidate_error_is_not_missing(self):
        for reply, state in ((failed("native failure"), "error"), (failed("timeout after 70.0s", True), "timeout")):
            ed = Editor({(f.GEOMETRY, "project"): reply, (f.GEOMETRY, "publib"): ok(geometry()),
                         (f.SOURCE, "publib"): ok(source())})
            result = f.inspect(ed.rpc, ed.try_rpc, designator="U1")
            self.assertEqual(result["candidates"][0]["geometry"], state)
            self.assertIn("error", result["candidates"][0])
            self.assertEqual(result["candidates"][1]["geometry"], "found")  # read and reported, never used
            self.assertEqual(result["resolved"]["source"], "unresolved")
            self.assertIsNone(result["resolved"]["libraryUuid"])
            self.assertEqual(result["outcome"], "incomplete")
            self.assertEqual(result["pads"], [])
            self.assertNotIn(("call", f.SOURCE, ["fpa", "publib"]), ed.calls)
        # A plain rpc that exits is adapted: server timeout -> timeout, other failure -> error.
        for message, state in (("call failed: timeout after 70.0s", "timeout"), ("call failed: blocked", "error")):
            def rpc(op, **kw):
                if op == "info":
                    return {"context": CTX}
                raise SystemExit(message)
            result = f.resolve_geometry(rpc, None, "fpa", "publib")
            self.assertEqual(result["candidates"][0]["geometry"], state)
            self.assertEqual(result["resolved"]["source"], "unresolved")

    def test_corner_radius_mask_paste_silk_parsed(self):
        ed = project_editor()
        result = f.inspect(ed.rpc, ed.try_rpc, designator="U1")
        pads = {p["number"]: p for p in result["pads"]}
        self.assertEqual(pads["1"]["cornerRadius"], 10)
        self.assertEqual(pads["1"]["mask"], {"expansion": 2.0})
        self.assertEqual(pads["1"]["paste"], {"expansion": 0})
        self.assertEqual(pads["1"]["sourceMatch"], "padId")
        self.assertEqual(result["layers"]["paste"]["state"], "complete")
        self.assertEqual([(a["id"], a["coversPads"]) for a in result["layers"]["paste"]["apertures"]],
                         [("a1", ["1"]), ("a2", ["2"])])
        silk = result["layers"]["silk"]["items"]
        self.assertEqual([s["id"] for s in silk], ["s1", "s2", "t1"])
        self.assertEqual(silk[0]["bbox"], [-70, -40, 70, -40])
        self.assertEqual(silk[2]["placement"], "not placed")
        other = result["layers"]["other"]["items"]
        self.assertEqual([(o["id"], o["layer"]) for o in other], [("k1", "COMPONENT_MARKING")])
        self.assertEqual({k: v for k, v in result["coverage"].items() if k != "model3d"},
                         dict.fromkeys(("pads", "cornerRadius", "maskExpansion", "maskOpenings", "paste", "silk"),
                                       "complete"))
        # Multi-layer pads report both sides.
        parsed = f.parse_source(source(pads=[("p1", pad_body("1", 0, 0, layer=12, mask=1, paste=-1))], drawings=[]))
        self.assertEqual(parsed["pads"][0]["mask"], {"expansion": {"top": 1, "bottom": 1}})

    def test_shared_mask_opening_covers_multiple_pads(self):
        ed = project_editor()
        openings = f.inspect(ed.rpc, ed.try_rpc, designator="U1")["layers"]["mask"]["openings"]
        self.assertEqual([(o["id"], o["coversPads"], o["bbox"]) for o in openings],
                         [("m1", ["1", "2"], [-65, -20, 15, 20]), ("m2", ["3"], [38, -18, 62, 18])])
        self.assertTrue(all(o["side"] == "top" for o in openings))

    def test_unknown_fields_reported_unknown(self):
        pads = [("p1", pad_body("1", -50, 0)),
                ("p2", pad_body("2", 0, 0, radius=None, topSolderExpansion=None)),
                ("p3", pad_body("3", 50, 0, specialPad=[{"layerId": 1}]))]
        drawings = [("m1", "FILL", {"layerId": 5, "path": [["R", 0, 0, 10, 10]]}),
                    ("x1", "WIDGET", {"layerId": 13})]
        ed = project_editor({(f.SOURCE, "project"): ok(source(pads=pads, drawings=drawings))})
        result = f.inspect(ed.rpc, ed.try_rpc, designator="U1")
        by = {p["number"]: p for p in result["pads"]}
        self.assertEqual(by["2"]["cornerRadius"], "unknown")
        self.assertEqual(by["2"]["mask"], {"expansion": "unknown"})
        self.assertEqual((by["3"]["cornerRadius"], by["3"]["shape"]), ("unknown", "unknown"))
        self.assertEqual(result["coverage"]["cornerRadius"], "partial")
        self.assertEqual(result["coverage"]["maskExpansion"], "partial")
        self.assertEqual(result["coverage"]["maskOpenings"], "partial")
        self.assertEqual(result["layers"]["mask"]["openings"][0]["bbox"], "unknown")
        self.assertEqual(result["layers"]["mask"]["openings"][0]["coversPads"], "unknown")
        self.assertEqual(result["layers"]["other"]["unrecognisedRecords"], ["WIDGET"])
        self.assertEqual(result["outcome"], "incomplete")
        # No source at all: every layer field unknown, never zero or empty.
        for reply in (ok(None), failed("blocked"), failed("timeout after 70.0s", True), ok("{\"efoo\": 1}")):
            ed = project_editor({(f.SOURCE, "project"): reply})
            result = f.inspect(ed.rpc, ed.try_rpc, designator="U1")
            self.assertEqual(result["coverage"]["pads"], "complete")
            for key in ("cornerRadius", "maskExpansion", "maskOpenings", "paste", "silk", "model3d"):
                self.assertEqual(result["coverage"][key], "unknown", key)
            self.assertTrue(all(p["cornerRadius"] == "unknown" and p["mask"]["expansion"] == "unknown"
                                for p in result["pads"]))
            self.assertEqual(result["layers"]["mask"], {"state": "unknown"})
            self.assertEqual(result["outcome"], "incomplete")
        self.assertEqual(f.inspect(ed.rpc, ed.try_rpc, designator="U1", source=False)["source"]["reason"],
                         "not requested")


if __name__ == "__main__":
    unittest.main()
