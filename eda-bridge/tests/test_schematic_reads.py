"""EB-003: No Connect state in schematic-pins. Synthetic data only."""
import json
import unittest

import schematic_reads

CTX = dict(project="proj", pcb="page1", type=1, tab="page1@proj", session="s1")
INFO = dict(doc=dict(documentType=1, uuid="page1", parentProjectUuid="proj", tabId="page1@proj"),
            schematicNetlist=True, context=CTX)


def netlist(nets):
    pins = {n: {"number": n, "name": "P" + n, "net": net} for n, net in nets.items()}
    return json.dumps({"projectId": "proj", "components": {"c": {"props": {"Designator": "U1"}, "pinInfoMap": pins}}})


def editor(rows, nets=None, parts=None, fail=None, info_after=None):
    """Fake rpc: info, netlist export, component list and pin rows."""
    nets = nets or {"1": "SIG", "2": "", "3": ""}
    parts = parts if parts is not None else [{"PrimitiveId": "u1", "ComponentType": "part", "Designator": "U1"},
                                             {"PrimitiveId": "r1", "ComponentType": "part", "Designator": "R1"}]
    infos = [INFO, INFO, INFO]
    if info_after:
        infos[-1] = info_after
    calls = []

    def rpc(op, **kw):
        calls.append((op, kw.get("path")))
        if op == "info":
            return infos.pop(0)
        path = kw["path"]
        if fail and path == fail:
            raise SystemExit(path.split(".")[1] + " failed: synthetic read error")
        if path == "sch_Netlist.getNetlist":
            return netlist(nets)
        if path == "sch_PrimitiveComponent.getAll":
            return parts
        if path == "sch_PrimitiveComponent.getAllPinsByPrimitiveId":
            assert kw["args"] == ["u1"]
            return rows
        raise AssertionError(path)
    rpc.calls = calls
    return rpc


def row(number, nc, pid=None):
    r = {"PrimitiveId": pid or "u1p" + number, "PinNumber": number, "PinName": "P" + number, "X": 0, "Y": 0}
    if nc is not ...:
        r["NoConnected"] = nc
    return r


class SchematicPins(unittest.TestCase):
    def by_number(self, result):
        return {p["number"]: p for p in result["pins"]}

    def test_nc_tristate_flagged_floating_connected(self):
        rpc = editor([row("1", False), row("2", True), row("3", False)])
        result = schematic_reads.pins(rpc, "U1")
        pins = self.by_number(result)
        self.assertEqual(result["coverage"], {"nets": "complete", "nc": "complete"})
        self.assertEqual(result["componentId"], "u1")
        self.assertEqual((pins["1"]["nc"], pins["1"]["state"], pins["1"]["net"]), (False, "connected", "SIG"))
        self.assertEqual((pins["2"]["nc"], pins["2"]["state"]), (True, "flagged"))
        self.assertEqual((pins["3"]["nc"], pins["3"]["state"]), (False, "floating"))
        self.assertIsNone(pins["1"]["ncFlagId"])
        self.assertEqual(result["context"]["page"], "page1")
        # Only read paths are called.
        self.assertTrue(all(op in ("info", "call") for op, _ in rpc.calls))

    def test_nc_unknown_when_component_off_page(self):
        rpc = editor([], parts=[{"PrimitiveId": "r1", "ComponentType": "part", "Designator": "R1"}])
        result = schematic_reads.pins(rpc, "U1")
        self.assertIsNone(result["componentId"])
        self.assertEqual(result["coverage"]["nc"], "unknown")
        self.assertIn("not on the active page", result["coverage"]["reason"])
        for pin in result["pins"]:
            self.assertEqual((pin["nc"], pin["state"], pin["ncFlagId"]), ("unknown", "unknown", None))
        self.assertEqual(self.by_number(result)["1"]["net"], "SIG")  # nets still reported

    def test_nc_unknown_on_read_failure_not_empty_string(self):
        for path in ("sch_PrimitiveComponent.getAll", "sch_PrimitiveComponent.getAllPinsByPrimitiveId"):
            result = schematic_reads.pins(editor([row("1", False)], fail=path), "U1")
            self.assertEqual(result["coverage"]["nc"], "unknown", path)
            self.assertIn("synthetic read error", result["coverage"]["reason"])
            for pin in result["pins"]:
                self.assertEqual(pin["nc"], "unknown")
                self.assertNotEqual(pin["nc"], "")
                self.assertIsNot(pin["nc"], False)
        moved = dict(INFO, context=dict(CTX, session="s2"))
        result = schematic_reads.pins(editor([row("1", False)], info_after=moved), "U1")
        self.assertEqual(result["coverage"]["nc"], "unknown")
        self.assertIn("changed", result["coverage"]["reason"])

    def test_nc_unknown_when_nonboolean(self):
        rows = [row("1", ...), row("2", None), row("3", "true")]
        result = schematic_reads.pins(editor(rows), "U1")
        self.assertEqual(result["coverage"]["nc"], "partial")
        self.assertIn("1, 2, 3", result["coverage"]["reason"])
        for pin in result["pins"]:
            self.assertEqual(pin["nc"], "unknown")
        pins = self.by_number(result)
        # A pin with a net is connected; without a net and without NC state it is unknown, never floating.
        self.assertEqual(pins["1"]["state"], "connected")
        self.assertEqual(pins["2"]["state"], "unknown")
        # Missing and duplicate pin rows are unknown too.
        result = schematic_reads.pins(editor([row("1", False), row("2", True), row("2", True, "dup")]), "U1")
        pins = self.by_number(result)
        self.assertEqual((pins["2"]["nc"], pins["3"]["nc"]), ("unknown", "unknown"))
        self.assertEqual(result["coverage"]["nc"], "partial")

    def test_flag_id_is_pin_primitive_id(self):
        result = schematic_reads.pins(editor([row("1", False), row("2", True, "pin-x"), row("3", False)]), "U1")
        pins = self.by_number(result)
        self.assertEqual(pins["2"]["ncFlagId"], "pin-x")
        self.assertIsNone(pins["3"]["ncFlagId"])


if __name__ == "__main__":
    unittest.main()
