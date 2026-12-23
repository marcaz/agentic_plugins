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


def board(teardrops="unknown"):
    raw = {k: [] for k in ("lines", "arcs", "vias", "pours", "fills", "freePads", "nets", "components")}
    raw["lines"] = [{"PrimitiveId": "t1", "Net": "SIG", "StartX": 0, "StartY": 0, "EndX": 10, "EndY": 0, "Layer": 1}]
    raw["coverage"] = {k: {"state": "complete"} for k in raw}
    raw["teardrops"] = []
    raw["coverage"]["teardrops"] = {"state": teardrops, "reason": "no verified typed enumeration"}
    return raw


def finding(*objs):
    row = {"errorType": "clearance", "objs": [o for o, _ in objs]}
    for i, (_, role) in enumerate(objs, 1):
        row[f"obj{i}"] = {"typeName": role}
    return row


class Copper(unittest.TestCase):
    def test_unknown_teardrops_make_copper_incomplete(self):
        import diagnostics
        import stale_nets
        from eda_client import live_model
        for raw in (None, board(), {k: v for k, v in board().items() if k != "teardrops"}):
            result = p.copper_verification(raw, {"outcome": "clean", "findings": []})
            self.assertEqual(result["overall"], "incomplete")
            self.assertEqual(result["drcOutcome"], "clean")
            self.assertEqual(result["teardrops"]["state"], "unknown")
            self.assertEqual(result["teardrops"]["manualInspection"], "pending")
            self.assertTrue(any("teardrop" in r for r in result["reasons"]))
        self.assertEqual(p.copper_verification(board(), {"outcome": "clean"})["regions"]["state"], "complete")
        # Only complete teardrop coverage (not available in the current API) could give a clean verdict.
        known = p.copper_verification(board("complete"), {"outcome": "clean", "findings": []})
        self.assertEqual((known["overall"], known["teardrops"]["state"]), ("clean", "complete"))
        partial = board("complete")
        partial["coverage"]["fills"] = {"state": "partial"}
        self.assertEqual(p.copper_verification(partial, {"outcome": "violations"})["overall"], "incomplete")
        self.assertEqual(p.copper_verification(board("complete"), {"outcome": "incomplete"})["overall"], "incomplete")
        # The same unknown coverage keeps snapshot comparison and stale-net reports incomplete.
        shot = {"raw": dict(board(), context={"project": "proj", "pcb": "pcb1"}), "timestamp": 1,
                "context": {"project": "proj", "pcb": "pcb1"}, "rules": {"r": 1}, "netlist": "N",
                "drc": {"outcome": "clean", "findings": []}}
        compared = diagnostics.compare(shot, dict(shot, timestamp=2))
        self.assertEqual(compared["outcome"], "incomplete")
        self.assertIn("teardrops", compared["incomplete"])
        report = stale_nets.find_stale(live_model(board()), {})
        self.assertIn("teardrops", report["incomplete"])

    def test_teardrop_and_region_classified_separately(self):
        regions = [{"primitiveId": "r1", "type": "Region", "net": "A"}, {"primitiveId": "r2", "type": "Region", "net": "A"}]
        findings = [finding(("r1", "TearDrop"), ("x1", "Track")), finding(("r2", "Region"), ("x2", "Track"))]
        rows = p.classify_regions(regions, findings)
        self.assertEqual([(r["id"], r["class"], r["evidence"]) for r in rows],
                         [("r1", "teardrop", "DRC teardrop"), ("r2", "region", "DRC region")])
        self.assertTrue(all("manualInspection" not in r for r in rows))
        history = {"teardrops": [{"id": "r1", "refs": ["x1"]}]}
        self.assertEqual(p.classify_regions(regions[:1], findings, history)[0]["evidence"],
                         "DRC teardrop + historical teardrop")
        result = p.copper_verification(None, {"outcome": "violations", "findings": findings})
        self.assertEqual(result["drcTeardropFindings"], 1)

    def test_unverifiable_region_unknown(self):
        regions = [{"primitiveId": "r1", "type": "Region"}, {"primitiveId": "r2", "type": "Region"},
                   {"primitiveId": "r3", "type": "Region"}, {"type": "Region"}]
        findings = [finding(("r2", "TearDrop"), ("r2", "Region")), finding(("x9", "TearDrop"), ("r1", "Track"))]
        history = {"teardrops": [{"id": "r3", "refs": []}]}
        rows = p.classify_regions(regions, findings, history)
        self.assertEqual([r["class"] for r in rows], ["unknown"] * 4)
        self.assertEqual([r["evidence"] for r in rows], ["none", "conflicting DRC roles",
                                                         "historical teardrop only, live confirmation pending",
                                                         "missing primitive ID"])
        self.assertTrue(all(r["manualInspection"] == "pending" for r in rows))
        self.assertEqual(p.classify_regions([], findings), [])


if __name__ == "__main__":
    unittest.main()
