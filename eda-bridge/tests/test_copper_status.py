"""Copper verification next to the native DRC verdict, and bounded netlist state in snapshots."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

import diagnostics as d
import eda_client as cli
import workflow as w

CTX = dict(project="project", pcb="board", session="abc", type=3)
DOC = dict(uuid="board", documentType=3)
INFO = dict(context=CTX, doc=DOC, protocol=2)


def board():
    return dict({k: [] for k in d.KEYS}, context=CTX, doc=DOC)


def editor(drc=None):
    """Synthetic PCB editor behind a plain rpc."""
    def rpc(op, **kw):
        if op == "info":
            return INFO
        if op == "dump_pcb":
            return board()
        if op == "call":
            path = kw["path"]
            if path == "pcb_Drc.check":
                return drc or []
            if path == "pcb_Drc.getCurrentRuleConfiguration":
                return {"rule": 1}
            if path == "pcb_Primitive.findPrimitives":
                return dict(items=[dict(primitiveId="r1", type="Region", net="A")], hasMore=False, total=1)
            return None
        raise AssertionError(op)
    return rpc


def netlist_reply(**result):
    return lambda op, **kw: {"ok": True, "result": dict(result, context=CTX), "error": None, "timeout": False}


def parse(*argv):
    return cli.build_parser()[0].parse_args(argv)


class CopperStatus(unittest.TestCase):
    def test_drc_clean_is_not_overall_clean_with_unknown_teardrops(self):
        result = w.execute(parse("drc"), None, editor(), netlist_reply(state="complete", text="x"))
        self.assertEqual(result["outcome"], "clean")
        self.assertEqual(result["overall"], "incomplete")
        self.assertEqual(result["copper"]["teardrops"]["state"], "unknown")
        self.assertEqual(result["copper"]["drcOutcome"], "clean")
        # The native verdict keeps its exit code; overall is reported beside it.
        out = io.StringIO()
        with patch.object(cli, "rpc", editor()), contextlib.redirect_stdout(out):
            cli.main(["drc"])
        self.assertEqual(json.loads(out.getvalue())["overall"], "incomplete")

    def test_snapshot_overall_incomplete_with_unknown_teardrops(self):
        shot = w.execute(parse("snapshot", "--out", "unused.json"), None, editor(),
                         netlist_reply(state="complete", text="NETLIST", elapsedMs=12))
        self.assertEqual(shot["netlistState"], {"state": "complete", "elapsedMs": 12})
        self.assertEqual(shot["netlist"], "NETLIST")
        self.assertEqual(shot["drc"]["outcome"], "clean")
        self.assertEqual(shot["overall"], "incomplete")
        self.assertEqual(shot["outcome"], "incomplete")

    def test_inspect_drc_has_copper_field(self):
        finding = dict(errorType="clearance", objs=["r1", "t9"], obj1=dict(typeName="TearDrop"),
                       obj2=dict(typeName="Track"))
        other = dict(errorType="clearance", objs=["x", "y"], obj1=dict(typeName="Track"), obj2=dict(typeName="Track"))
        rpc = editor([dict(name="category", list=[finding, other])])
        for cmd in ("inspect-drc", "repair-plan"):
            argv = [cmd, "--id", "r1", "--net", "A"] + (["--dry-run"] if cmd == "repair-plan" else [])
            result = w.execute(parse(*argv), None, rpc)
            self.assertEqual(result["overall"], "incomplete")
            self.assertEqual(result["copper"]["drcOutcome"], "violations")
            self.assertEqual(len(result["findings"]), 1)
            classified = result["query"]["classified"]
            self.assertEqual([c["id"] for c in classified], ["r1"])
            self.assertIn(classified[0]["class"], ("teardrop", "region", "unknown"))

    def test_snapshot_netlist_state_timeout_vs_empty_vs_error(self):
        def snap(try_rpc):
            return w.execute(parse("snapshot", "--out", "unused.json"), None, editor(), try_rpc)
        cases = [(netlist_reply(state="timeout", elapsedMs=180000), "timeout"),
                 (netlist_reply(state="empty", elapsedMs=5), "empty"),
                 (netlist_reply(state="error", error="native failure"), "error"),
                 (lambda op, **kw: {"ok": False, "result": None, "error": "boom", "timeout": False}, "error"),
                 (lambda op, **kw: {"ok": False, "result": None, "error": "client timeout", "timeout": True},
                  "transport_timeout"),
                 (lambda op, **kw: {"ok": True, "result": "text", "error": None, "timeout": False}, "invalid"),
                 (netlist_reply(state="complete", text="  "), "invalid")]
        states = []
        for try_rpc, expected in cases:
            shot = snap(try_rpc)
            states.append(shot["netlistState"]["state"])
            self.assertEqual(shot["netlistState"]["state"], expected)
            self.assertIsNone(shot["netlist"])
            self.assertEqual(shot["outcome"], "incomplete")
        self.assertEqual(snap(netlist_reply(state="timeout"))["netlistState"], {"state": "timeout"})
        # Without try_rpc, a plain rpc failure is adapted, and a server timeout stays a timeout.
        def failing(op, **kw):
            if op == "pcb_netlist":
                raise SystemExit("pcb_netlist failed: timeout after 190.0s")
            return editor()(op, **kw)
        shot = w.execute(parse("snapshot", "--out", "unused.json"), None, failing)
        self.assertEqual(shot["netlistState"]["state"], "transport_timeout")
        changed = dict(CTX, session="other")
        moved = lambda op, **kw: {"ok": True, "result": dict(state="complete", text="N", context=changed),
                                  "error": None, "timeout": False}
        with self.assertRaisesRegex(ValueError, "changed"):
            snap(moved)
