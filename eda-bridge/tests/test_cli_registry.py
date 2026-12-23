"""Command registry, stub routing, existing-command pass-through, try_rpc timeouts and pcb-read bounds."""
import argparse
import contextlib
import io
import json
import socket
import tempfile
import unittest
import urllib.error
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

import automation
import bridge_commands
import eda_client as cli
import projects
import workflow
from test_projects import snapshot

EXISTING = ("status", "call", "dump", "retag", "repour", "schematic-pins", "schematic-netlist", "doctor", "drc",
            "inspect-drc", "repair-plan", "snapshot", "verify", "apply", "api", "project-diff", "schematic-erc")


def parse(*argv):
    return cli.build_parser()[0].parse_args(argv)


def run_cli(*argv):
    out = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out):
        try:
            cli.main(list(argv))
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue()


class Registry(unittest.TestCase):
    def test_all_commands_registered(self):
        _, sub = cli.build_parser()
        for name in EXISTING + bridge_commands.NEW_COMMANDS:
            self.assertIn(name, sub.choices)
        self.assertEqual(parse("doctor", "--expect-project", "p").expect_project, "p")
        self.assertEqual(parse("apply", "plan.json", "--recovery", "r.zip", "--snapshot", "s.json").snapshot, "s.json")
        diff = parse("project-diff", "a", "b", "--before-netlist", "x", "--after-netlist", "y")
        self.assertEqual((diff.before_netlist, diff.after_netlist), ("x", "y"))
        erc = parse("schematic-erc", "--snapshot", "s", "--supplier-listings", "l", "--live-supplier")
        self.assertEqual((erc.snapshot, erc.supplier_listings, erc.live_supplier), ("s", "l", True))
        for name in bridge_commands.NEW_COMMANDS:
            self.assertTrue(sub.choices[name].get_default("bridge"), name)

    def test_no_duplicate_registration(self):
        names = []
        original = argparse._SubParsersAction.add_parser

        def counting(self, name, **kw):
            names.append(name)
            return original(self, name, **kw)
        with patch.object(argparse._SubParsersAction, "add_parser", counting):
            _, sub = cli.build_parser()
        self.assertEqual([n for n, c in Counter(names).items() if c > 1], [])
        self.assertEqual(set(names), set(sub.choices))
        # Re-registering an existing command is an argparse error, which is why it never happens.
        with self.assertRaises(argparse.ArgumentError):
            bridge_commands.register(sub, cli.cmd_workflow)

    def test_stub_reports_incomplete(self):
        with tempfile.TemporaryDirectory() as temp:
            def write(name, value="{}"):
                path = Path(temp) / name
                path.write_text(value, encoding="utf-8")
                return str(path)
            cases = [
                ("pcb_inspect.netlist_read", ["pcb-netlist"]),
                ("sch_edit.request_from_text_replace", ["schematic-text-replace", "page", "t1", "--expect", "a", "--new", "b"]),
                ("sch_edit.request_from_nc_wire", ["schematic-nc-wire", "U1", "1", "--flag-id", "f", "--line", "0", "0", "10", "0"]),
                ("wire_split.request_from_wire_split", ["schematic-wire-split", "w1", "--spec", write("split.json")]),
                ("sch_replace.request_from_device_replace", ["schematic-replace", "U1", "lib", "dev"]),
                ("footprints.inspect", ["footprint-inspect", "U1"]),
                ("footprints.clone_preview", ["footprint-clone-preview", write("edits.json")]),
                ("footprints.request_from_footprint_bind", ["footprint-bind", write("bind.json")]),
                ("footprints.verify_binding", ["footprint-bind-verify", write("b.json"), write("a.json"), write("p.json")]),
            ]
            for target, argv in cases:
                stub = Mock(side_effect=NotImplementedError)
                rpc = Mock(side_effect=AssertionError("no live call"))
                with patch(target, stub), patch.object(cli, "rpc", rpc):
                    code, out = run_cli(*argv)
                self.assertEqual(code, 2, target)
                self.assertEqual(json.loads(out), {"outcome": "incomplete", "error": "not implemented"}, target)
                stub.assert_called_once()
                rpc.assert_not_called()

    def test_existing_paths_pass_through_stubs(self):
        doc = dict(documentType=1, uuid="sheet", parentProjectUuid="project", tabId="tab")
        ctx = dict(project="project", pcb="sheet", type=1, tab="tab", session="s")
        info = dict(doc=doc, schematicNetlist=True, context=ctx)
        component = dict(props={"Designator": "U1"}, pinInfoMap={"1": dict(number="1", name="A", net="CLK")})
        netlist = json.dumps(dict(projectId="project", components={"a": component}))
        legacy = workflow.schematic_pins(Mock(side_effect=[info, netlist, info]), "U1")
        routed = workflow.execute(parse("schematic-pins", "U1"), None, Mock(side_effect=[info, netlist, info]))
        self.assertEqual(routed["pins"][0]["net"], legacy["pins"][0]["net"])
        self.assertEqual(routed["context"], legacy["context"])
        leaf = dict(rule="ATTRMATCHCODE", type="warn", primitives=[dict(primitiveId="x")])
        erc = automation.run(parse("schematic-erc"), Mock(side_effect=[info, [leaf], info]))
        expected = automation.electrical([leaf])
        self.assertEqual(erc["findings"], expected["findings"])
        self.assertEqual(erc["outcome"], expected["outcome"])
        with tempfile.TemporaryDirectory() as temp:
            def write(name, value):
                path = Path(temp) / name
                path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
                return str(path)
            before = write("before.json", snapshot("copy"))
            plain = projects.diff(snapshot("copy"), snapshot("copy"))
            result = automation.run(parse("project-diff", before, before), None)
            self.assertEqual(result["netlist"]["coverage"], "not_supplied")
            self.assertEqual(result["outcome"], plain["outcome"])
            text = write("net.enet", "not a netlist\n")
            result = automation.run(parse("project-diff", before, before, "--before-netlist", text,
                                          "--after-netlist", text), None)
            self.assertNotEqual(result["netlist"]["coverage"], "complete")
            self.assertEqual(result["outcome"], "incomplete")
            self.assertEqual(result["schematicOutcome"], plain["outcome"])
            with self.assertRaisesRegex(ValueError, "together"):
                automation.run(parse("project-diff", before, before, "--before-netlist", text), None)

    def test_try_rpc_client_timeout_is_timeout(self):
        for error in (TimeoutError("read"), socket.timeout("read"), urllib.error.URLError(socket.timeout("c"))):
            with patch.object(cli.urllib.request, "urlopen", side_effect=error):
                reply = cli.try_rpc("info")
            self.assertEqual((reply["ok"], reply["timeout"]), (False, True), error)
        with patch.object(cli.urllib.request, "urlopen", side_effect=urllib.error.URLError(ConnectionRefusedError())):
            self.assertEqual(cli.try_rpc("info"), {"ok": False, "result": None, "error": "server unreachable",
                                                   "timeout": False})
        for body, timeout in (({"ok": False, "error": "timeout after 70s"}, True),
                              ({"ok": False, "error": "pcb_netlist failed"}, False)):
            response = Mock()
            response.read.return_value = json.dumps(body).encode()
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            with patch.object(cli.urllib.request, "urlopen", return_value=response):
                self.assertEqual(cli.try_rpc("info")["timeout"], timeout)
        with patch.object(cli.urllib.request, "urlopen") as urlopen:
            refused = cli.try_rpc("call", path="sch_PrimitiveWire.modify", args=[])
        self.assertEqual((refused["ok"], refused["timeout"]), (False, False))
        urlopen.assert_not_called()

    def test_pcb_read_timeout_bounds(self):
        args = parse("pcb-read", "--pcb", "board", "--netlist", "--dump", "--timeout", "600", "--ready-timeout", "60")
        params, total = bridge_commands.scoped_read_params(args)
        self.assertEqual((params["netlistTimeoutMs"], params["readyTimeoutMs"]), (600000, 60000))
        self.assertEqual(params["include"], ["dump", "netlist"])
        self.assertGreater(total, 600 + 60)
        self.assertLessEqual(total, bridge_commands.SERVER_TIMEOUT_LIMIT)
        for argv in (("--netlist", "--ready-timeout", "61"), ("--netlist", "--timeout", "0.5"),
                     ("--netlist", "--timeout", "601"), ()):
            rpc = Mock()
            with self.assertRaises(ValueError, msg=argv):
                bridge_commands.run(parse("pcb-read", "--pcb", "board", *argv), None, rpc, None)
            rpc.assert_not_called()
        ctx = dict(project="project", pcb="sheet", type=1, tab="tab", session="s")
        reply = dict(project="project", pcb="board", prior=ctx, opened=True, restored=True, stopped=None,
                     netlist=dict(state="timeout", elapsedMs=60000))
        rpc = Mock(side_effect=[dict(context=ctx), reply])
        result = bridge_commands.run(parse("pcb-read", "--pcb", "board", "--netlist"), None, rpc, None)
        self.assertEqual(result["outcome"], "incomplete")
        op, kw = rpc.call_args.args[0], rpc.call_args.kwargs
        self.assertEqual((op, kw["timeout"], kw["params"]["project"]), ("pcb_scoped_read", 150, "project"))
