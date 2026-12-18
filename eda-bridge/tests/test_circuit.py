"""Synthetic EasyEDA schematic geometry tests. Never call an editor."""
from copy import deepcopy
import json
import unittest
from xml.etree import ElementTree

import circuit


def pin(number, name, x, y):
    return dict(number=number, name=name, x=x, y=y, nc=False, net="")


def connect(source, target, net="DATA"):
    return {"from": source, "to": target, "page": "A", "net": net}


class CircuitTests(unittest.TestCase):
    def setUp(self):
        self.controller = dict(id="c", ref="U1", x=-20, y=10, bounds=[-30,-10,-10,30],
                               pins=[pin("1", "TX", 0, 0), pin("2", "RX", 0, 20)])
        self.resistor = dict(id="r", ref="R1", x=200, y=0, bounds=[190,-5,210,5],
                             pins=[pin("1","A",180,0), pin("2","B",220,0)])
        self.page = dict(id="A", schematic="S", name="Main", obstacles=[],
                         components=[self.controller, self.resistor], wires=[])
        self.before = dict(project="project", pages=[self.page])
        self.part = dict(page="A", ref="U2", libraryUuid="library", uuid="device",
                         pins=[pin("3", "TXD", -20, 0), pin("4", "RXD", -20, 20)],
                         bounds=[-10,-10,10,30], x=130, y=0)
        self.spec = dict(parts=[self.part], connections=[connect("U1.TX","U2.TXD","TX"),
                                                        connect("U1.RX","U2.RXD","RX")])

    def example(self):
        plan = circuit.plan(self.before, self.spec)
        after = deepcopy(self.before)
        page = after["pages"][0]
        part = dict(id="new", ref="U2", libraryUuid="library", uuid="device", rotation=0, mirror=False,
                    pins=[pin("3","TXD",110,0), pin("4","RXD",110,20)], bounds=[120,-10,140,30], x=130, y=0)
        page["components"].append(part)
        for i, net in enumerate(("TX", "RX")):
            page["components"][0]["pins"][i]["net"] = part["pins"][i]["net"] = net
            page["wires"].append(dict(id=net, net=net, line=[0,i*20,110,i*20]))
        return plan, after

    def test_exact_intent(self):
        before = deepcopy(self.before)
        plan, after = self.example()
        self.assertEqual(self.before, before)
        self.assertEqual(plan, circuit.plan(before, self.spec))
        self.assertEqual(plan["steps"][1]["from"], "U1.1")
        self.assertEqual(plan["steps"][2]["to"], "U2.4")
        self.assertEqual(len(plan["pinChanges"]), 4)
        self.assertEqual(circuit.verify(before, after, json.loads(json.dumps(plan)))["outcome"], "verified")
        pins = after["pages"][0]["components"][-1]["pins"]
        pins[0]["net"], pins[1]["net"] = "RX", "TX"
        self.assertEqual(circuit.verify(before, after, plan)["outcome"], "failed")

    def test_side_effects_and_missed_pin(self):
        for kind in ("moved", "missed", "extra", "name", "device", "parent", "nc"):
            with self.subTest(kind=kind):
                plan, after = self.example()
                page = after["pages"][0]
                r = page["components"][1]
                if kind == "moved":
                    r["x"] += 1
                if kind == "missed":
                    page["wires"][0]["line"][0] += 1
                if kind == "extra":
                    r["pins"][0]["net"] = "RX"
                if kind == "name":
                    page["wires"][0]["net"] = "Tx"
                if kind == "device":
                    page["components"][-1]["uuid"] = "another"
                if kind == "parent":
                    page["schematic"] = "Elsewhere"
                if kind == "nc":
                    r["pins"][0]["nc"] = True
                self.assertEqual(circuit.verify(self.before, after, plan)["outcome"], "failed")

    def test_pin_fanout_merged_groups(self):
        self.controller["pins"][0]["net"] = "DATA"
        self.page["wires"].append(dict(id="w", net="DATA", line=[0,-50,0,0]))
        spec = dict(connections=[connect("U1.1","R1.1")])
        plan = circuit.plan(self.before, spec)
        after = deepcopy(self.before)
        page = after["pages"][0]
        page["wires"] = [dict(id="merged", net="DATA", line=[[0,-50,0,0],[180,0,0,0]])]
        page["components"][1]["pins"][0]["net"] = "DATA"
        self.assertEqual(circuit.verify(self.before, after, plan)["outcome"], "verified")
        page["wires"][0]["line"][0][1] = -51
        self.assertEqual(circuit.verify(self.before, after, plan)["outcome"], "failed")

    def test_auto_place_and_transform(self):
        del self.part["x"], self.part["y"]
        self.part.update(rotation=90, mirror=True)
        self.page["obstacles"].append([-50,-50,50,50])
        step = circuit.plan(self.before, dict(parts=[self.part]))["steps"][0]
        x, y = step["x"], step["y"]
        self.assertEqual(step["bounds"], [x-30,y-10,x+10,y+10])
        self.assertEqual(step["pins"][0], pin("3","TXD",x,y+20))
        self.assertGreater(max(abs(x), abs(y)), 50)

    def test_detours_and_impossible_path(self):
        self.page.update(obstacles=[[50,-10,80,30]], bounds=[-50,-60,250,60])
        self.page["wires"].append(dict(id="other",net="GND",line=[90,-40,90,25]))
        spec = dict(connections=[connect("U1.1","R1.1")])
        line = circuit.plan(self.before, spec)["steps"][0]["line"]
        self.assertGreater(len(line), 4)
        self.assertEqual((line[:2],line[-2:]), ([0,0],[180,0]))
        self.page["obstacles"] = [[50,-60,80,60]]
        with self.assertRaisesRegex(ValueError, "route"):
            circuit.plan(self.before, spec)

    def test_conflicts(self):
        for change in (dict(nc=True), dict(net="tx"), dict(name="RX")):
            snap = deepcopy(self.before)
            snap["pages"][0]["components"][0]["pins"][0].update(change)
            with self.assertRaises(ValueError):
                circuit.plan(snap, self.spec)
        for change in (dict(ref="R1"), dict(x=200), dict(rotation=45), dict(mirror="False")):
            with self.assertRaises(ValueError):
                circuit.plan(self.before, dict(parts=[dict(self.part, **change)]))

    def test_stale_and_partial(self):
        plan, after = self.example()
        for change in (dict(coverage="partial"), dict(complete=False), dict(pages=[])):
            self.assertEqual(circuit.verify(self.before, dict(after, **change), plan)["outcome"], "incomplete")
        plan["steps"][1]["line"][0] += 10
        with self.assertRaises(ValueError):
            circuit.preview(self.before, plan)
        self.assertEqual(circuit.verify(self.before, after, plan)["outcome"], "incomplete")

    def test_scope_and_safe_svg(self):
        self.before["pages"].append(dict(id="B", name="Main", schematic="S", components=[],
                                         obstacles=[], wires=[]))
        self.spec["connections"][0]["net"] = '<script>alert("123")</script>'
        plan = circuit.plan(self.before, self.spec)
        svg = circuit.preview(self.before, plan)
        ElementTree.fromstring(svg)
        self.assertEqual(svg.count("Before"), 2)
        self.assertNotIn("<script>", svg)
        self.assertIn("&lt;script&gt;", svg)
        self.spec["connections"][0]["page"] = "B"
        with self.assertRaises(ValueError):
            circuit.plan(self.before, self.spec)

    def test_fractional_native_coordinates(self):
        self.part["x"] = 130.2
        self.part["pins"][0]["x"] = -20.1
        self.controller["pins"][0]["x"] = 0.125
        self.page["obstacles"].append([50.2, -15.75, 80.25, 30.1])
        self.spec["connections"].pop()
        plan = circuit.plan(self.before, self.spec)
        line = plan["steps"][1]["line"]
        self.assertEqual(line[:2], [0.125, 0])
        self.assertEqual(line[-2:], [110.1, 0])
        self.assertGreater(len(line), 4)

    def test_missing_and_mismatched_library_bindings(self):
        self.part["device"] = dict(footprint=dict(uuid="P"), symbols=[dict(uuid="S")])
        plan, after = self.example()
        placement = after["pages"][0]["components"][-1]
        self.assertEqual(circuit.verify(self.before, after, plan)["outcome"], "incomplete")
        placement.update(symbol="S", footprint="Q")
        self.assertEqual(circuit.verify(self.before, after, plan)["outcome"], "failed")
        placement.update(footprint="P")
        self.assertEqual(circuit.verify(self.before, after, plan)["outcome"], "verified")

    def test_illegal_wire_touch_and_overlapping_pin(self):
        self.page["wires"].append(dict(id="w", net="OTHER", line=[0,-50,0,0]))
        with self.assertRaises(ValueError):
            circuit.plan(self.before, self.spec)
        self.page["wires"] = []
        self.resistor["pins"][0].update(x=0, y=0)
        with self.assertRaises(ValueError):
            circuit.plan(self.before, self.spec)

    def test_packed_editor_lines_and_zero_length_points(self):
        wire = dict(id="w", net="A", line=[0,0,10,0,10,0,10,10,0,0,0,-10])
        self.assertEqual(list(circuit._segments(wire)), [(0,0,10,0),(10,0,10,10),(0,-10,0,0)])
        self.assertEqual(list(circuit._segments(dict(wire,line=[1,1,1,1]))), [(1,1,1,1)])
        self.assertEqual(list(circuit._segments(dict(wire,line=[[0,0,0,0,10,0]]))), [(0,0,10,0)])
        with self.assertRaises(ValueError):
            list(circuit._segments(dict(line=wire["line"])))

    def test_existing_paths_and_protected_wires(self):
        self.controller["pins"][0]["net"] = "DATA"
        self.resistor["pins"][0]["net"] = "DATA"
        spec = dict(connections=[connect("U1.1", "R1.1")])
        self.page["wires"] = [dict(id="w", net="DATA", line=[[0,0,90,0], [90,0,180,0]])]
        with self.assertRaisesRegex(ValueError, "already wired"):
            circuit.plan(self.before, spec)
        for state in (dict(locked=True), dict(group="protected")):
            self.page["wires"] = [dict(id="w", net="DATA", line=[0,-50,0,0], **state)]
            with self.assertRaisesRegex(ValueError, "route"):
                circuit.plan(self.before, spec)

    def test_reject_stale_baseline_or_ambiguous_pin_name(self):
        plan = circuit.plan(self.before, self.spec)
        self.resistor["x"] += 1
        with self.assertRaisesRegex(ValueError, "stale"):
            circuit.preview(self.before, plan)
        self.controller["pins"][1]["name"] = "TX"
        with self.assertRaisesRegex(ValueError, "ambiguous pin"):
            circuit.plan(self.before, self.spec)

    def test_invalid_snapshots(self):
        for edit in (dict(obstacles=None), dict(components={}),
                     dict(wires=[dict(id="w", net="A", line=[0,0,1,1])]),
                     dict(wires=[dict(id="w", net="A", line=[[0,0,1]])])):
            with self.assertRaises(ValueError):
                circuit.plan(dict(self.before, pages=[dict(self.page, **edit)]), self.spec)
        self.page["components"][0]["pins"][0]["x"] = float("nan")
        with self.assertRaises(ValueError):
            circuit.plan(self.before, self.spec)


if __name__ == "__main__":
    unittest.main()
