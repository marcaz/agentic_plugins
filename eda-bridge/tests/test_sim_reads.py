"""New read operations through the real server and the simulated editor (synthetic data only)."""
import unittest

from simbridge import NODE, SimBridge


@unittest.skipUnless(NODE, "requires Node with built-in WebSocket")
class SimReads(unittest.TestCase):
    def test_sheet_state_and_inventory_over_transport(self):
        with SimBridge() as sim:
            self.assertEqual(sim.hello["info"]["sheetEdits"], {op: True for op in (
                "text.modify", "pin.noConnect", "wire.create", "wire.modify", "wire.delete", "component.modify")})
            state = sim.rpc("sheet_state")
            self.assertEqual(state["context"]["project"], "proj")
            self.assertEqual(state["texts"]["t1"]["Content"], "Prüfpunkt Ω\nzweite Zeile")
            self.assertEqual([r["NoConnected"] for r in state["pinRows"]["u1"]], [False, True, False])
            self.assertEqual(state["coverage"], {"texts": "complete", "pinRows": "complete", "nc": "complete"})
            self.assertEqual(state["pins"]['["U1","1"]'], "SIG")

            inventory = sim.rpc("board_inventory")
            self.assertEqual(inventory["project"]["uuid"], "proj")
            self.assertEqual(inventory["boards"]["rows"], [{"name": "Board", "schematic": "sch1", "pcb": "pcb1"}])
            self.assertEqual(inventory["tabs"]["active"], "page1@proj")
            self.assertEqual(inventory["pcbs"]["state"], "complete")

            scoped = sim.rpc("pcb_scoped_read", params={"project": "proj", "pcb": "pcb1",
                                                        "include": ["dump", "netlist"], "netlistTimeoutMs": 5000})
            self.assertEqual((scoped["stopped"], scoped["opened"], scoped["restored"]), (None, True, True))
            self.assertEqual(scoped["netlist"]["state"], "complete")

            # Guarded native writes stay blocked on the raw path at the client and the server.
            with self.assertRaises(SystemExit):
                sim.rpc("call", path="sch_PrimitiveText.modify", args=["t1", {"content": "x"}])
            reply = sim.http({"op": "call", "path": "sch_PrimitiveText.modify", "args": ["t1", {"content": "x"}]})
            self.assertEqual(reply, {"ok": False, "error": "blocked guarded operation, use a reviewed plan"})

            seen = sim.inspect()
            self.assertEqual(seen["log"]["writes"], [])
            self.assertEqual(seen["world"]["active"], "page1")
            self.assertEqual(seen["world"]["texts"]["t1"]["Content"], "Prüfpunkt Ω\nzweite Zeile")


if __name__ == "__main__":
    unittest.main()
