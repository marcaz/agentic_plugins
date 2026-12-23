"""Integration checks with synthetic evidence and no EasyEDA connection."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

import automation
import projects
import workflow
import server
from version import VERSION
from test_engineering import spec
from test_projects import snapshot


class Automation(TestCase):
    def test_strict_erc(self):
        leaf = dict(rule="conflict", type="error", primitives=[dict(primitiveId="x")])
        self.assertEqual(automation.electrical([])["outcome"], "clean")
        self.assertEqual(automation.electrical([{"children":[leaf]}])["outcome"], "violations")
        for value in (None, True, [{}], [dict(leaf, primitives=[{}])], [{"list":[]}], [dict(leaf,type="other")]):
            self.assertEqual(automation.electrical(value)["outcome"], "incomplete")

    def test_incomplete_or_unstable_capture(self):
        ctx = dict(type=1, session="s", pcb="p", project="x", tab="t")
        info = dict(context=ctx,doc=dict(documentType=1,uuid="p",tabId="t"))
        shot = dict(expected=ctx,project="x",session="s",pages=[dict(id="p",schematic="a")],
                    coverage="complete",rules=[dict(schematic="a",tree=[])],errors=[])
        partial = deepcopy(shot)
        partial["rules"][0]["tree"] = None
        self.assertEqual(automation.stable_capture(Mock(side_effect=[info,partial,info]))["coverage"],"partial")
        changed = deepcopy(shot)
        changed["pages"][0]["name"] = "changed"
        with self.assertRaisesRegex(ValueError,"unstable"):
            automation.stable_capture(Mock(side_effect=[info,shot,info,info,changed,info]))

    def test_new_sheet_device_evidence_and_direct_ports(self):
        source = snapshot("copy")
        source["pages"][0]["components"][0]["ref"] = "U9"
        request = spec()
        request.pop("existing")
        item = request["parts"][0]
        item.update(page="@new",x=100,y=0)
        request.update(newPages=[dict(id="@new",name="Interface",schematic="copy-sch")],
                       connections=[],ports=[dict(page="copy",x=10,y=0,net="IN",direction="OUT"),
                                             dict(page="@new",x=90,y=0,net="IN",direction="IN")],
                       flags=[dict(page="@new",x=110,y=0,net="GND",flag="Ground")])
        automation.checked_spec(source, request)
        plan = projects.plan(source, request)
        self.assertEqual([s["action"] for s in plan["steps"]],["create-page","place","port","port","flag"])
        self.assertIn("<svg",projects.preview(source,plan))
        request["flags"][0]["net"] = "other"
        with self.assertRaises(ValueError):
            automation.checked_spec(source,request)

    def test_delayed_sheet_name_requires_complete_readback_and_never_replays(self):
        import argparse
        import tempfile
        from pathlib import Path
        import json
        before = snapshot("copy")
        before.update(expected={}, recovery=dict(file="copy.zip",sha256="d"*64))
        plan = projects.plan(before, dict(newPages=[dict(id="@io",name="IO",schematic="copy-sch")]))
        after = deepcopy(before)
        after["pages"].append(dict(after["pages"][0], id="created", name="IO", components=[]))
        for actual in [before, after]:
            attempts = []
            def rpc(op, **kw):
                if op == "info":
                    return dict(extension=VERSION,protocol=2)
                params = kw["params"]
                attempts.append(params["kind"])
                if params["kind"] == "project-begin":
                    return dict(approved=True,runId=params["runId"])
                raise SystemExit("apply_plan failed: sheet name mismatch")
            with tempfile.TemporaryDirectory() as td, patch.object(automation, "archive",
                    return_value=(before["recovery"], {"copy"})), patch.object(automation,
                    "stable_capture",side_effect=[before,actual]), patch.object(automation.time,"sleep"):
                def save(name, value):
                    path = Path(td)/name
                    path.write_text(json.dumps(value),encoding="utf-8")
                    return str(path)
                args = argparse.Namespace(before=save("baseline",before), plan=save("plan",plan),
                    recovery="copy.zip",original=save("orig",snapshot("original")),journal=str(Path(td)/"log"))
                result = automation.execute_project(args,rpc)
                self.assertEqual(attempts, ["project-begin","project-next"])
                self.assertEqual(result["outcome"],"verified" if actual is after else "incomplete")

    def test_v4_direct_pin_marker_preflight(self):
        before = snapshot("copy")
        for action in ("port", "flag"):
            marker = dict(action=action, page="copy", x=10, y=0)
            with self.assertRaisesRegex(ValueError, "dangling wire"):
                automation.check_marker_support("4.1.128", before, [marker])
            automation.check_marker_support("4.1.128", before, [
                dict(action="wire", page="copy", line=[10,0,50,0]), marker])
            with self.assertRaisesRegex(ValueError, "dangling wire"):
                automation.check_marker_support("4.1.128", before, [
                    dict(action="place", page="@new", pins=[dict(x=10,y=0)]), dict(marker,page="@new")])

    def test_old_extension_refuses_project_writes(self):
        bridge = server.Bridge()
        bridge.hello = dict(info=dict(protocol=2,extension="0.3.0",context=dict(session="s")))
        request = dict(op="apply_plan",params=dict(kind="project-begin",expected=dict(session="s")))
        self.assertFalse(bridge.rpc(request, 1)["ok"])

    def test_old_server_and_mixed_editor_report(self):
        report = workflow.doctor(lambda _:dict(connected=True),
                                 Mock(return_value=dict(extension="0.2.1",protocol=2,editor="synthetic")))
        self.assertIsNone(report["versions"]["server"])
        self.assertEqual(report["versions"]["extension"],"0.2.1")
        self.assertNotEqual(report["versions"]["client"],report["versions"]["extension"])
