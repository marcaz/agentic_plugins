"""Footprint resolution, layer coverage, clone preview and guarded binding (EB-006, EB-012).

All IDs, names and coordinates are invented. No live editor is used.
"""
import argparse
import copy
import json
import os
import tempfile
import unittest

import footprints as f
import sheet_edit
from simbridge import NODE, SimBridge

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


def plain_rpc(editor):
    """eda_client.rpc-shaped adapter over the synthetic editor (exits on failure)."""
    def rpc(op, **kw):
        if op == "info":
            return {"context": CTX}
        reply = editor.try_rpc(op, **kw)
        if not reply["ok"]:
            raise SystemExit(f"{op} failed: {reply['error']}")
        return reply["result"]
    return rpc


def snapshot(footprint="fpa", library="publib", nc=False, wire=(0, 0, 10, 0), extra=None):
    u1 = {"id": "c1", "ref": "U1", "x": 0, "y": 0, "footprint": footprint, "footprintLibrary": library,
          "symbol": "sym1", "properties": {"Model": "m1"},
          "pins": [{"number": "1", "name": "A", "x": 10, "y": 0, "net": "SIG", "nc": False},
                   {"number": "2", "name": "B", "x": 10, "y": 10, "net": "", "nc": nc}]}
    u2 = {"id": "c2", "ref": "U2", "x": 100, "y": 0, "footprint": "fpa", "footprintLibrary": "publib", "symbol": "sym1",
          "pins": [{"number": "1", "name": "A", "x": 110, "y": 0, "net": "SIG", "nc": False}]}
    u2.update(extra or {})
    return {"coverage": "complete", "pages": [{"id": "page1", "components": [u1, u2],
                                               "wires": [{"id": "w1", "line": list(wire), "net": "SIG"}]}]}


def pcb_dump(model="m1"):
    raw = {k: [] for k in ("lines", "arcs", "vias", "pours", "fills", "freePads", "nets")}
    raw["components"] = [{"PrimitiveId": "pc1", "Designator": "U1", "Model3D": {"uuid": model, "z": 0},
                          "pads": [{"PrimitiveId": "pc1p1", "PadNumber": "1", "Net": "SIG"}]}]
    raw["teardrops"] = []
    raw["coverage"] = {k: {"state": "complete"} for k in raw}
    raw["coverage"]["teardrops"] = {"state": "unknown"}
    return raw


def bind_plan(uuid="fpb", library="projlib"):
    pads = f.normal_pads(geometry("fpb")["pads"])
    return {"steps": [{"op": "component.modify", "id": "c1", "before": {"PrimitiveId": "c1"},
                       "set": {"footprint": {"uuid": uuid, "libraryUuid": library}},
                       "acceptReassignedFootprint": {"libraryUuid": library, "pads": pads}}]}


def sheet_state(footprint=("fpa", "publib")):
    def comp(cid, ref, x):
        return {"PrimitiveId": cid, "ComponentType": "part", "Designator": ref, "UniqueId": "uid-" + cid, "X": x, "Y": 0,
                "Rotation": 0, "Mirror": False, "AddIntoBom": True, "AddIntoPcb": True, "Symbol": {"uuid": "sym1"},
                "SubPartName": "", "Component": {"uuid": "dev1"}, "PrimitiveLock": False, "GroupId": "",
                "Footprint": {"uuid": footprint[0], "libraryUuid": footprint[1]}, "Name": "Same Name"}
    return {"context": CTX, "components": {"c1": comp("c1", "U1", 0), "c2": comp("c2", "U2", 100)}, "wires": {},
            "pins": {}, "pinRows": {}, "texts": {}, "coverage": {"texts": "complete", "pinRows": "complete", "nc": "complete"}}


def binding(cid="c1", ref="U1", new=("fpb", "project"), old=("fpa", "publib")):
    return {"ref": ref, "componentId": cid, "expectFootprint": {"uuid": old[0], "libraryUuid": old[1]},
            "newFootprint": {"uuid": new[0], "libraryUuid": new[1]}}


def bind_editor():
    return Editor({(f.GEOMETRY, "project"): ok(geometry("fpb"))})


class Binding(unittest.TestCase):
    def test_clone_preview_shows_ids_replacements_ownership(self):
        ed = project_editor({(f.GEOMETRY, "publib"): ok(geometry())})
        request = {"original": {"designator": "U1"}, "clone": {"library": "project", "name": "SYNTH_COPY"},
                   "instances": ["c1"], "pads": {"2": {"cornerRadius": 5, "x": 1, "maskExpansion": 1.5}},
                   "maskOpenings": [{"layer": "TOP_SOLDER_MASK", "bbox": [-65, -20, 65, 20]}]}
        result = f.clone_preview(plain_rpc(ed), request, snapshot())
        self.assertEqual(result["original"]["footprint"], "fpa")
        self.assertEqual(result["original"]["resolved"]["source"], "project")
        self.assertEqual(result["original"]["component"]["id"], "c1")
        self.assertEqual(result["replacements"], [
            {"pad": "2", "field": "cornerRadius", "before": 10, "after": 5},
            {"pad": "2", "field": "x", "before": 0, "after": 1},
            {"pad": "2", "field": "maskExpansion", "before": 2.0, "after": 1.5}])
        self.assertEqual([(p["number"], p["x"], p["y"]) for p in result["pads"]], [("1", -50, 0), ("2", 1, 0), ("3", 50, 0)])
        self.assertEqual(result["cornerRadii"][1], {"pad": "2", "before": 10, "after": 5})
        openings = result["mask"]["openings"]
        self.assertEqual([o["id"] for o in openings["before"]], ["m1", "m2"])
        self.assertEqual(openings["after"][0]["coversPads"], ["1", "2", "3"])
        self.assertEqual(result["paste"]["apertures"]["after"], "unchanged")
        self.assertEqual(result["silk"]["after"], "unchanged")
        self.assertEqual(result["model3d"]["aligned"], "unknown")
        self.assertEqual(result["affectedInstances"], [
            {"page": "page1", "id": "c1", "ref": "U1", "footprintLibrary": "publib", "selected": True},
            {"page": "page1", "id": "c2", "ref": "U2", "footprintLibrary": "publib", "selected": False}])
        self.assertEqual(result["ownership"], {"library": "project", "libraryUuid": "projlib-uuid",
                                               "originalSource": "project"})
        self.assertEqual(result["externalAccess"], [{"call": f.GEOMETRY, "libraryUuid": "publib"}])
        self.assertEqual(result["writes"], [])
        self.assertTrue(all(c[1] in (f.GEOMETRY, f.SOURCE, f.PROJECT_LIBRARY, "sch_PrimitiveComponent.getAll")
                            for c in ed.calls))
        for bad in ({"clone": {"library": "publib"}}, {"updateSource": True}, {"pads": {"9": {"x": 1}}},
                    {"instances": ["c9"]}, {"syncPcb": True}):
            with self.assertRaises(ValueError, msg=bad):
                f.clone_preview(plain_rpc(project_editor()), dict(request, **bad), snapshot())
        self.assertEqual(f.clone_preview(plain_rpc(project_editor()), request)["affectedInstances"], "unknown")

    def test_bind_refuses_non_project_target(self):
        ed = bind_editor()
        for new in (("fpb", "publib"), ("fpb", "other-lib")):
            with self.assertRaisesRegex(ValueError, "not in the project library"):
                f.prepare_footprint_bind(plain_rpc(ed), {"bindings": [binding(new=new)]})
        # Project library UUID is accepted when the editor confirms it; unreadable target geometry is refused.
        prepared = f.prepare_footprint_bind(plain_rpc(ed), {"bindings": [binding(new=("fpb", "projlib-uuid"))]})
        self.assertEqual(prepared["evidence"]["projectLibraryUuid"], "projlib-uuid")
        for reply in (ok(None), failed("boom"), failed("timeout after 70.0s", True)):
            ed = Editor({(f.GEOMETRY, "project"): reply})
            with self.assertRaisesRegex(ValueError, "not readable from the project library"):
                f.prepare_footprint_bind(plain_rpc(ed), {"bindings": [binding()]})
        for bad in ({"bindings": [binding()], "updateSource": True}, {"bindings": [binding()], "syncPcb": True},
                    {"bindings": [binding(new=("fpa", "publib"))]}, {"bindings": []},
                    {"bindings": [binding(), binding()]}, {"bindings": [dict(binding(), name="U1")]}):
            with self.assertRaises(ValueError, msg=bad):
                f.check_spec(bad)

    def test_bind_matches_by_id_not_name(self):
        request = f.prepare_footprint_bind(plain_rpc(bind_editor()), {"bindings": [binding()]})
        state = sheet_state()
        built = f.build_footprint_bind(state, request)
        self.assertEqual([s["id"] for s in built["steps"]], ["c1"])  # c2 shares the name and footprint, untouched
        self.assertEqual(built["review"]["matching"], "component ID")
        for bad, why in ((binding(cid="c9"), "unknown component ID"), (binding(ref="U2"), "stale binding"),
                         (binding(old=("fpz", "publib")), "stale binding")):
            with self.assertRaisesRegex(ValueError, why):
                f.build_footprint_bind(state, dict(request, bindings=[bad]))
        moved = sheet_state()
        moved["components"]["c1"]["Footprint"] = {"uuid": "fpb", "libraryUuid": "project"}
        with self.assertRaisesRegex(ValueError, "stale binding"):
            f.build_footprint_bind(moved, request)
        # Reassigned IDs: acceptance carries the target pads; interpretation reports the new ID.
        step = built["steps"][0]
        self.assertEqual(step["acceptReassignedFootprint"]["libraryUuid"], "project")
        self.assertEqual([p["number"] for p in step["acceptReassignedFootprint"]["pads"]], ["1", "2", "3"])
        rows = [{"index": 0, "op": "component.modify", "id": "c1", "status": "completed",
                 "reassigned": {"from": "fpb", "to": "fpb-r"}}]
        item = f.interpret_footprint_bind({"steps": built["steps"]}, rows, {"state": "verified"})
        self.assertEqual((item["state"], item["bindings"][0]["bound"]), ("bound", "fpb-r"))
        rows[0]["status"] = "unattempted"
        self.assertEqual(f.interpret_footprint_bind({"steps": built["steps"]}, rows, {})["state"], "unchanged")

    def test_bind_has_no_library_write_or_pcb_sync_steps(self):
        ed = bind_editor()
        request = f.prepare_footprint_bind(plain_rpc(ed), {"bindings": [binding()]})
        built = f.build_footprint_bind(sheet_state(), request)
        sheet_edit.validate_steps(built["steps"])
        self.assertEqual({s["op"] for s in built["steps"]}, {"component.modify"})
        self.assertEqual([set(s["set"]) for s in built["steps"]], [{"footprint"}])
        self.assertEqual(built["review"]["libraryWrites"], [])
        self.assertEqual(built["review"]["pcbSync"], "never")
        self.assertTrue(all(c[1].split(".")[1].startswith("get") and not c[1].startswith("pcb_") for c in ed.calls))
        # request_from reads the spec file and keeps only validated bindings.
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "spec.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"bindings": [binding()]}, fh)
            self.assertEqual(f.request_from_footprint_bind(argparse.Namespace(spec=path)), {"bindings": [binding()]})

    @unittest.skipUnless(NODE, "requires Node with built-in WebSocket")
    def test_bind_end_to_end_over_simulated_editor(self):
        pads = [{"padId": "pad" + n, "padNumber": n, "shape": "RECT", "type": "SMD", "plated": True, "x": x, "y": 0,
                 "rotation": 0, "width": 10, "height": 20, "layerIds": [1, 7, 5]} for n, x in (("1", 0), ("2", 20))]
        world = {"footprints": {"lib/fp-u1": {"uuid": "fp-u1", "pads": pads},
                                "project/fp-new": {"uuid": "fp-new", "pads": pads},
                                "project/fp-new-r": {"uuid": "fp-new-r", "pads": pads}},
                 "reassign": {"fp-new": "fp-new-r"}}
        spec = {"ref": "U1", "componentId": "u1", "expectFootprint": {"uuid": "fp-u1", "libraryUuid": "lib"},
                "newFootprint": {"uuid": "fp-new", "libraryUuid": "project"}}
        with SimBridge(world=world) as sim:
            plan = sheet_edit.preview(sim.rpc, "footprint-bind", {"bindings": [spec]})
            self.assertEqual(sheet_edit.regenerate(sim.rpc, plan), plan)
            before = sim.inspect()["world"]["components"]
            reply = sim.rpc("apply_plan", params=dict(plan, recovery={"file": "synthetic.zip", "sha256": "a" * 64}),
                            timeout=60)
            self.assertEqual(reply["rows"][0]["status"], "completed", reply)
            self.assertEqual(reply["rows"][0]["reassigned"], {"from": "fp-new", "to": "fp-new-r"})
            self.assertEqual(reply["verification"]["state"], "verified", reply["verification"])
            verification = sheet_edit.verify_state(plan, sheet_edit.read_state(sim.rpc))
            self.assertEqual(verification["state"], "verified", verification)
            seen = sim.inspect()
            after = seen["world"]["components"]
            self.assertEqual(after["u1"]["Footprint"], {"uuid": "fp-new-r", "libraryUuid": "project"})
            self.assertEqual({k: v for k, v in after["u1"].items() if k != "Footprint"},
                             {k: v for k, v in before["u1"].items() if k != "Footprint"})
            self.assertEqual(after["r1"], before["r1"])
            self.assertEqual([w["path"] for w in seen["log"]["writes"]], ["sch_PrimitiveComponent.modify"])
            self.assertEqual(seen["log"]["pcbCalls"], [])
            self.assertEqual(seen["log"]["approvals"], 1)

    def test_verify_binding_untouched_geometry_pins_pcb(self):
        before, plan = snapshot(), bind_plan()
        after = snapshot("fpb", "projlib")
        sources = "original footprint source\n"
        result = f.verify_binding(before, after, plan, pcb_dump(), pcb_dump(), sources, sources)
        self.assertEqual(result["outcome"], "verified", result)
        self.assertEqual(result["schematic"], {"onlyFootprintChanged": True, "pins": "unchanged", "wires": "unchanged",
                                               "reassigned": []})
        self.assertEqual((result["pcb"]["state"], result["model3d"]["state"]), ("unchanged", "unchanged"))
        self.assertEqual(result["originalSources"]["state"], "unchanged")
        # A reassigned ID in the planned library is accepted and reported.
        moved = f.verify_binding(before, snapshot("fpb-r", "projlib"), plan, pcb_dump(), pcb_dump(), sources, sources)
        self.assertEqual(moved["schematic"]["reassigned"], [{"componentId": "c1", "from": "fpb", "to": "fpb-r"}])
        self.assertEqual(moved["outcome"], "verified")
        # Every changed dimension fails verification.
        failures = [
            (snapshot("fpb", "projlib", extra={"footprint": "fpz"}), pcb_dump(), sources),        # other instance rebound
            (snapshot("fpb", "projlib", wire=(0, 0, 20, 0)), pcb_dump(), sources),                # wire split changed
            (snapshot("fpb", "otherlib"), pcb_dump(), sources),                                   # wrong library
            (after, pcb_dump("m2"), sources),                                                     # PCB / 3D transform
            (after, pcb_dump(), sources + "edited"),                                              # original source edited
        ]
        for snap_after, pcb_after, source_after in failures:
            result = f.verify_binding(before, snap_after, plan, pcb_dump(), pcb_after, sources, source_after)
            self.assertEqual(result["outcome"], "failed", result)
        pins = copy.deepcopy(after)
        pins["pages"][0]["components"][0]["pins"][0]["net"] = "OTHER"
        result = f.verify_binding(before, pins, plan, pcb_dump(), pcb_dump(), sources, sources)
        self.assertEqual((result["outcome"], result["schematic"]["pins"]), ("failed", "changed"))
        # Missing evidence is incomplete, never verified.
        self.assertEqual(f.verify_binding(before, after, plan)["outcome"], "incomplete")
        self.assertEqual(f.verify_binding(before, after, plan, pcb_dump(), None, sources, sources)["pcb"]["state"],
                         "incomplete")

    def test_verify_binding_unknown_nc_is_unknown(self):
        sources = "src"
        result = f.verify_binding(snapshot(nc="unknown"), snapshot("fpb", "projlib", nc="unknown"), bind_plan(),
                                  pcb_dump(), pcb_dump(), sources, sources)
        self.assertEqual(result["schematic"]["pins"], "unknown")
        self.assertEqual(result["outcome"], "incomplete")
        changed = f.verify_binding(snapshot(nc="unknown"), snapshot("fpb", "projlib", nc=True), bind_plan(),
                                   pcb_dump(), pcb_dump(), sources, sources)
        self.assertEqual((changed["schematic"]["pins"], changed["outcome"]), ("changed", "failed"))


if __name__ == "__main__":
    unittest.main()
