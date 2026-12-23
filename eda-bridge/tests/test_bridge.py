import copy
import threading
import unittest
from unittest.mock import Mock

import diagnostics as d
import eda_client as cli
import epru
import policy
import server
import workflow as w
from version import VERSION


CTX = dict(project="project", pcb="board", session="abc", type=3)
DOC = dict(uuid="board", documentType=3)
INFO = dict(context=CTX, doc=DOC, protocol=2)


def board():
    return dict({k: [] for k in d.KEYS}, context=CTX, doc=DOC)


class Coverage(unittest.TestCase):
    def test_legacy(self):
        raw = {"components": [{"PrimitiveId": "c", "pads": [{"PrimitiveId": "p"}]}]}
        model = cli.live_model(raw)
        self.assertIn("teardrops=unknown", cli.summary(model))
        self.assertEqual(model["pads"][0]["component_id"], "c")
        self.assertEqual(model["pads"][0]["id"], "p")

    def test_empty_error_malformed_and_partial(self):
        for value, expected in [([], "0"), ({"__error": "failed"}, "error"), ([None], "partial")]:
            model = cli.live_model({"teardrops": value})
            self.assertIn("teardrops=" + expected, cli.summary(model))
        raw = dict(board(), coverage={"teardrops": {"hasMore": True}},
                   components=[dict(PrimitiveId="c", pads={"__error":"failed"})])
        self.assertIn("pads=partial", cli.summary(cli.live_model(raw)))
        self.assertIn("teardrops=partial", cli.summary(cli.live_model(raw)))

    def test_offline(self):
        data = '\n'.join('{"type":"DOCHEAD"}||{"docType":"PCB","uuid":"' + uid + '"}|' for uid in ("a", "b"))
        data += '\n{"type":"TEARDROP","id":"t"}||{"path":[1,2],"refs":["x"]}|'
        with self.assertRaises(ValueError):
            epru.load_pcb(data)
        model = epru.load_pcb(data, "b", 123)
        self.assertEqual(model["source"]["timestamp"], 123)
        self.assertEqual(model["teardrops"][0]["path"], [1,2])


class Diagnostics(unittest.TestCase):
    def test_groups_and_fill_ids(self):
        def capture(fill):
            return d.drc([dict(name="category", list=[
                dict(objs=[fill, x], obj1=dict(typeName="Copper Region(Filled)", suffix="(N): "+fill),
                     obj2=dict(typeName="TearDrop"), errorType="clearance") for x in ("a","b")])])
        first = capture("foo")
        self.assertEqual(first["findings"][0]["category"], ["category"])
        self.assertEqual(len(d.difference(first, capture("bar"))["persistent"]), 2)
        self.assertEqual(len(d.difference(first, d.drc([]))["resolved"]), 2)

    def test_malformed(self):
        for bad in (False, None, {}, [{}], [{"list": None}], [{"list": []}], [{"__error":"failure"}]):
            self.assertEqual(d.drc(bad)["outcome"], "incomplete")

    def test_compare(self):
        raw = board()
        segment = dict(PrimitiveId="a", StartX=0, StartY=1, EndX=2, EndY=3)
        raw.update(lines=[segment], arcs=[segment], vias=[dict(PrimitiveId="b", X=0, Y=0)])
        a = dict(raw=raw, timestamp=1, context=CTX, rules={"r":1}, netlist="N", drc=d.drc([]))
        b = copy.deepcopy(a)
        b["raw"]["arcs"] = copy.deepcopy(b["raw"]["arcs"])
        b["timestamp"] = 2
        b["raw"]["lines"][0].update(StartX=2, StartY=3, EndX=0, EndY=1)
        b["raw"]["vias"][0]["X"] = .00001
        b["raw"]["arcs"][0].update(StartX=2, StartY=3, EndX=0, EndY=1)
        result = d.compare(a,b)
        self.assertEqual(result["changed"], [("arcs","a")])
        self.assertEqual(result["precision_drift"], [("vias","b")])
        del b["raw"]["teardrops"]
        self.assertEqual(d.compare(a,b)["outcome"], "incomplete")

    def test_scope_review(self):
        raw = board()
        raw["pours"] = [dict(PrimitiveId="p", Net="A", PrimitiveLock=False)]
        raw["nets"] = ["A","B"]
        plan = w.make_plan(raw, cli.build_parser()[0].parse_args(["retag","A","B"]))
        a = dict(raw=raw, timestamp=1, context=CTX, rules={"r":1}, netlist="N", drc=d.drc([]))
        b = copy.deepcopy(a)
        b["timestamp"] = 2
        b["raw"]["pours"][0]["Net"] = "B"
        b["raw"]["fills"] = [dict(PrimitiveId="f", PourPrimitiveId="p")]
        self.assertFalse(any(d.compare(a,b,plan)["scope"].values()))
        b["raw"]["pours"][0]["Layer"] = 2
        self.assertEqual(d.compare(a,b,plan)["scope"]["unexpected"], [("pours","p")])

    def test_schematic_pins(self):
        import json
        doc = dict(documentType=1, uuid="sheet", parentProjectUuid="project")
        info = dict(doc=doc, schematicNetlist=True, context=dict(CTX, pcb="sheet", type=1))
        component = dict(props={"Designator":"U1"}, pinInfoMap={"1":dict(number="1",name="A",net="CLK")})
        data = dict(projectId="project", components={"a":component})
        def read(after=info):
            return w.schematic_pins(Mock(side_effect=[info,json.dumps(data),after]), "U1")
        self.assertEqual(read()["pins"][0]["net"], "CLK")
        with self.assertRaises(ValueError):
            read(dict(info, context=dict(info["context"], session="new")))
        data["components"]["b"] = component
        with self.assertRaises(ValueError):
            read()
        data["components"].pop("b")
        data["projectId"] = "other"
        with self.assertRaises(ValueError):
            read()

    def test_doctor(self):
        http = Mock(return_value={"connected": True})
        self.assertEqual(w.doctor(http, Mock(return_value=INFO), "other")["state"], "wrong_pcb")
        self.assertEqual(w.doctor(http, Mock(return_value={"doc": DOC}))["state"], "unsupported_capability")
        self.assertEqual(w.doctor(http, Mock(side_effect=SystemExit))["state"], "editor_unresponsive")
        self.assertEqual(w.doctor(http, Mock(return_value={"doc":None}))["state"], "no_active_pcb")
        self.assertEqual(w.doctor(Mock(return_value={}), None)["state"], "socket_disconnected")
        self.assertEqual(w.doctor(Mock(side_effect=SystemExit), None)["state"], "server_unavailable")

    def test_context_switch(self):
        reader = w.Reader(Mock(side_effect=[INFO, INFO, [], dict(INFO, context=dict(CTX, session="changed"))]))
        with self.assertRaises(ValueError):
            reader.strict()

    def test_candidates_and_unresolved_objects(self):
        reader = w.Reader(Mock(return_value=INFO))
        reader.strict = Mock(return_value=d.drc([dict(errorType="clearance", objs=["fill","old"],
            obj1=dict(typeName="Copper Region(Filled)"), obj2=dict(typeName="TearDrop"))]))
        reader.dump = Mock(return_value=dict(board(), fills=[dict(PrimitiveId="fill",PourPrimitiveId="pour")]))
        reader.optional = Mock(return_value=None)
        reader.regions = Mock(return_value=([dict(primitiveId=oid, type="Region", net="A")
                                            for oid in ("old","ordinary")], "filtered"))
        result = reader.inspect("old","A")
        self.assertEqual(result["target_status"], "unresolved")
        self.assertEqual(result["objects"]["fill"]["parent_pour"], "pour")
        self.assertEqual([x["evidence"] for x in result["query"]["candidates"]],
                         ["DRC teardrop","candidate only"])

    def test_cursor(self):
        reader = w.Reader(Mock(return_value=INFO))
        reader.optional = Mock(side_effect=[dict(items=[1], hasMore=True, nextCursor="next"),
                                            dict(items=[2], hasMore=False,total=2)])
        self.assertEqual(reader.regions("A"), ([1,2], "filtered"))
        reader.optional = Mock(return_value=dict(items=[], hasMore=True))
        self.assertEqual(reader.regions("A")[1], "partial")


class Guard(unittest.TestCase):
    def test_classification(self):
        self.assertEqual(policy.classify(dict(op="call", path="pcb_PrimitiveLine.getAll")), "read")
        for req in [dict(op="invoke", params=dict(get="pcb_PrimitivePour.get", method="rebuildCopperRegion")),
                    dict(op="list_api", params=dict(get="pcb_PrimitiveLine.delete")),
                    dict(op="call",path="pcb_Drc.check",args=[[{"$call":"pcb_PrimitiveLine.modify"}]]),
                    dict(op="call",path="dmt_EditorControl.saveDocument"),
                    dict(op="call",path="pcb_Drc.overwriteNetRules"),
                    dict(op="call",path="pcb_SelectControl.clearSelected"),
                    dict(op="set_net"), dict(op="unknown"), dict(op="repour")]:
            self.assertNotEqual(policy.classify(req), "read")
            self.assertFalse(server.Bridge().rpc(req, 0)["ok"])

    def test_old_extension_read_only(self):
        b = server.Bridge()
        b.attach(Mock())
        b.hello = {"info": {"extension": "0.1.7"}}
        self.assertFalse(b.rpc(dict(op="apply_plan",params=dict(expected=CTX)), 1)["ok"])
        self.assertEqual(w.context({"doc":DOC})["pcb"], "board")

    def test_reconnect(self):
        b = server.Bridge()
        old = Mock()
        b.attach(old)
        ev, box = threading.Event(), []
        b.pending[1] = ev, box
        b.attach(Mock())
        b.on_message({"kind":"hello"},old)
        self.assertIsNone(b.hello)
        self.assertTrue(ev.is_set())
        self.assertFalse(box[0]["ok"])
        self.assertFalse(b.pending)

    def test_project_handshake_isolation(self):
        hello = dict(kind="hello", info=dict(INFO, extension=VERSION))
        self.assertTrue(server.matches_project(hello, "project"))
        self.assertFalse(server.matches_project(dict(kind="hello", info=INFO), "project"))
        for msg in (hello, None, {}, dict(kind="hello", info={}), dict(kind="res", info=INFO)):
            self.assertFalse(server.matches_project(msg, "another"))

    def test_exact_pours(self):
        raw = board()
        raw["pours"] = [dict(PrimitiveId="p", Net="A", PrimitiveLock=False)]
        args = cli.build_parser()[0].parse_args(["repour","--ids","p"])
        self.assertEqual(w.make_plan(raw,args)["affected_pours"], ["p"])
        for ids in ([],["x"],["p","p"]):
            args.ids = ids
            with self.assertRaises(ValueError):
                w.make_plan(raw,args)

    def test_retag(self):
        raw = board()
        raw.update(nets=["A","B"], pours=[dict(PrimitiveId="p", Net="A", PrimitiveLock=False)])
        args = cli.build_parser()[0].parse_args(["retag","A","B"])
        self.assertEqual([x["action"] for x in w.make_plan(raw,args)["steps"]], ["retag","repour"])
        del raw["vias"]
        with self.assertRaises(ValueError):
            w.make_plan(raw,args)

