"""Bounded PCB netlist reads, labelled sync status and copper/teardrop coverage (EB-007, EB-008).

All IDs, designators, nets and coordinates are invented.
"""
import json
import unittest

import pcb_inspect as p

PCB_CTX = {"project": "proj", "pcb": "pcb1", "type": 3, "tab": "pcb1@proj", "session": "s1"}
SCH_CTX = {"project": "proj", "pcb": "page1", "type": 1, "tab": "page1@proj", "session": "s1"}


def info(ctx):
    return lambda op, **kw: {"context": ctx}


def reply(result=None, ok=True, error=None, timeout=False):
    calls = []

    def try_rpc(op, **kw):
        calls.append((op, kw))
        return {"ok": ok, "result": result, "error": error, "timeout": timeout}
    try_rpc.calls = calls
    return try_rpc


def netlist(pins, project="proj"):
    components = {}
    for i, (ref, rows) in enumerate(sorted(pins.items())):
        components[f"c{i}"] = {"props": {"Designator": ref},
                               "pinInfoMap": {n: {"number": n, "net": net} for n, net in rows.items()}}
    return json.dumps({"projectId": project, "components": components})


SCHEMATIC = {"U1": {"1": "VCC", "2": "$1N4", "3": ""}, "R1": {"1": "$1N4", "2": "GND"}}


def dump(pins, coverage="complete"):
    return {"components": [{"PrimitiveId": f"pc{i}", "Designator": ref,
                            "pads": [{"PrimitiveId": f"pc{i}p{n}", "PadNumber": n, "Net": net} for n, net in rows.items()]}
                           for i, (ref, rows) in enumerate(sorted(pins.items()))],
            "coverage": {"components": {"state": coverage}}}


class NetlistRead(unittest.TestCase):
    def test_timeout_vs_empty_vs_error(self):
        cases = [({"state": "timeout", "elapsedMs": 60000, "error": "no netlist within 60000 ms"}, "timeout"),
                 ({"state": "empty", "elapsedMs": 4}, "empty"),
                 ({"state": "error", "elapsedMs": 2, "error": "native failure"}, "error"),
                 ({"state": "invalid", "elapsedMs": 2, "error": "netlist is null"}, "invalid"),
                 ({"state": "complete", "elapsedMs": 9, "text": "  "}, "invalid"),
                 ({"state": "bogus"}, "invalid"),
                 ({"state": "complete", "elapsedMs": 9, "text": "NET"}, "complete")]
        for result, state in cases:
            try_rpc = reply(dict(result, context=PCB_CTX))
            out = p.netlist_read(info(PCB_CTX), try_rpc, timeout=60)
            self.assertEqual(out["state"], state, result)
            self.assertEqual(out["outcome"], "complete" if state == "complete" else "incomplete")
            self.assertEqual(("text" in out), state == "complete")
            self.assertEqual(try_rpc.calls[0][0], "pcb_netlist")
            self.assertEqual(try_rpc.calls[0][1]["params"], {"format": "EasyEDA", "timeoutMs": 60000})
            self.assertGreater(try_rpc.calls[0][1]["timeout"], 60)
        # Server-side failure is an error, not empty.
        self.assertEqual(p.netlist_read(info(PCB_CTX), reply(ok=False, error="blocked"))["state"], "error")
        # Context change during the read is refused; bounds are checked before any read.
        with self.assertRaisesRegex(ValueError, "changed"):
            p.netlist_read(info(PCB_CTX), reply({"state": "complete", "text": "N", "context": dict(PCB_CTX, pcb="x")}))
        for bad in (0, 601):
            with self.assertRaises(ValueError):
                p.netlist_read(info(PCB_CTX), reply(AssertionError), timeout=bad)
        with self.assertRaisesRegex(ValueError, "PCB"):
            p.netlist_read(info(SCH_CTX), reply({"state": "complete"}))

    def test_transport_timeout_classified(self):
        out = p.netlist_read(info(PCB_CTX), reply(ok=False, error="client timeout, effects unknown", timeout=True))
        self.assertEqual(out["state"], "transport_timeout")
        self.assertEqual(out["outcome"], "incomplete")
        # Scoped read of another PCB: bounded, stops are errors, never complete.
        scoped = {"project": "proj", "pcb": "pcb2", "opened": True, "restored": True, "stopped": None,
                  "netlist": {"state": "timeout", "elapsedMs": 5000}}
        try_rpc = reply(scoped)
        out = p.netlist_read(info(SCH_CTX), try_rpc, pcb="pcb2", timeout=5)
        self.assertEqual(out["state"], "timeout")
        params = try_rpc.calls[0][1]["params"]
        self.assertEqual((params["include"], params["netlistTimeoutMs"], params["project"]), (["netlist"], 5000, "proj"))
        self.assertGreater(try_rpc.calls[0][1]["timeout"], 5 + 30)
        out = p.netlist_read(info(SCH_CTX), reply(dict(scoped, stopped="not_ready_or_prompt", netlist=None)), pcb="pcb2")
        self.assertEqual(out["state"], "error")
        self.assertIn("not_ready_or_prompt", out["error"])
        done = dict(scoped, netlist={"state": "complete", "elapsedMs": 3, "text": "N"}, restored=False)
        out = p.netlist_read(info(SCH_CTX), reply(done), pcb="pcb2")
        self.assertEqual((out["state"], out["outcome"]), ("complete", "incomplete"))
        out = p.netlist_read(info(SCH_CTX), reply(ok=False, error="timeout after 150.0s", timeout=True), pcb="pcb2")
        self.assertEqual(out["state"], "transport_timeout")


class Sync(unittest.TestCase):
    def test_fallback_is_labelled_and_never_true(self):
        failed = {"state": "timeout", "elapsedMs": 60000}
        same = p.sync_status(netlist(SCHEMATIC), failed, dump(SCHEMATIC))
        self.assertEqual(same["method"], "component-pad-fallback")
        self.assertEqual(same["label"], p.FALLBACK_LABEL)
        self.assertEqual(same["synchronized"], "unknown")
        self.assertEqual(same["differences"], [])
        stale = dict(SCHEMATIC, R1={"1": "$1N4", "2": "OLD"})
        differs = p.sync_status(netlist(SCHEMATIC), failed, dump(stale))
        self.assertIs(differs["synchronized"], False)
        self.assertEqual(differs["differences"], [{"pin": "R1.2", "schematic": "GND", "pcb": "OLD", "why": "net differs"}])
        # No fallback input: unknown, never true or false.
        none = p.sync_status(netlist(SCHEMATIC), failed)
        self.assertEqual((none["synchronized"], none["method"], none["label"]), ("unknown", "none", None))
        # Even a complete native read that is not recognised falls back with a label.
        fallback = p.sync_status(netlist(SCHEMATIC), {"state": "complete", "text": "not json"}, dump(SCHEMATIC))
        self.assertEqual((fallback["method"], fallback["synchronized"]), ("component-pad-fallback", "unknown"))

    def test_stale_pcb_not_synchronized(self):
        stale = {"U1": {"1": "VCC", "2": "$1N4", "3": ""}, "R1": {"1": "$1N4", "2": "OLD_GND"}, "R9": {"1": "X"}}
        result = p.sync_status(netlist(SCHEMATIC), {"state": "complete", "text": netlist(stale)})
        self.assertEqual(result["method"], "native-netlist")
        self.assertIs(result["synchronized"], False)
        self.assertEqual([d["pin"] for d in result["differences"]], ["R1.2", "R9.1"])
        # A PCB missing a schematic part is stale too.
        missing = {"U1": SCHEMATIC["U1"]}
        self.assertIs(p.sync_status(netlist(SCHEMATIC), {"state": "complete", "text": netlist(missing)})["synchronized"],
                      False)

    def test_native_sync_true_only_when_complete(self):
        renumbered = {"U1": {"1": "VCC", "2": "$2N9", "3": ""}, "R1": {"1": "$2N9", "2": "GND"}}
        ok = p.sync_status(netlist(SCHEMATIC), {"state": "complete", "text": netlist(renumbered)})
        self.assertIs(ok["synchronized"], True)
        self.assertEqual((ok["method"], ok["label"]), ("native-netlist", None))
        for read in ({"state": "empty"}, {"state": "timeout"}, {"state": "transport_timeout"}, {"state": "error"},
                     {"state": "complete", "text": "{}"}, {}):
            self.assertEqual(p.sync_status(netlist(SCHEMATIC), read)["synchronized"], "unknown", read)
        self.assertEqual(p.sync_status(None, {"state": "complete", "text": netlist(SCHEMATIC)})["synchronized"], "unknown")
        self.assertEqual(p.sync_status("garbage", {"state": "complete", "text": netlist(SCHEMATIC)})["synchronized"],
                         "unknown")
        other = p.sync_status(netlist(SCHEMATIC), {"state": "complete", "text": netlist(SCHEMATIC, project="other")})
        self.assertEqual(other["synchronized"], "unknown")


if __name__ == "__main__":
    unittest.main()
