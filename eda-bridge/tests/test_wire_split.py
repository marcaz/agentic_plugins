"""EB-010 guarded wire split and branch reroute. Synthetic data only (invented IDs and coordinates).

The regression topology mirrors the documented case with neutral labels: one grouped wire joins
U1.2, C1.2, U1.3, R1.1 and R2.2. After the split the groups are {U1.2, C1.2} and {U1.3, R1.1, R2.2};
the rerouted branch crosses the retained wire at an interior point without a junction.
"""
import argparse
import copy
import json
import tempfile
import unittest
from pathlib import Path

import sheet_edit
import wire_split

CTX = dict(project="proj", pcb="page1", type=1, tab="page1@proj", session="s1")
DOC = dict(uuid="page1", documentType=1, parentProjectUuid="proj", tabId="page1@proj")


def part(cid, ref, x, pins):
    comp = {"PrimitiveId": cid, "ComponentType": "part", "Designator": ref, "UniqueId": "uid-" + cid, "X": x, "Y": 0,
            "Rotation": 0, "Mirror": False, "AddIntoBom": True, "AddIntoPcb": True,
            "Component": {"uuid": "dev-" + cid, "libraryUuid": "lib", "name": "Device " + ref},
            "Symbol": {"uuid": "sym-" + cid, "libraryUuid": "lib"}, "Footprint": {"uuid": "fp-" + cid, "libraryUuid": "lib"},
            "SubPartName": "", "Name": "Device " + ref, "Manufacturer": "Example Co", "ManufacturerId": "EX-" + ref,
            "Supplier": "Example Supplier", "SupplierId": "S-" + ref, "PrimitiveLock": False, "GroupId": ""}
    rows = [{"PrimitiveId": f"{cid}p{n}", "PinNumber": n, "PinName": "P" + n, "X": px, "Y": py, "NoConnected": False}
            for n, (px, py) in pins.items()]
    return comp, rows


def world():
    """Components, pin rows and wires of the synthetic page (also used by the simulated-editor tests)."""
    parts = [part("u1", "U1", 0, {"1": (10, 0), "2": (10, 10), "3": (10, 20)}),
             part("c1", "C1", 40, {"1": (40, 60), "2": (50, 30)}),
             part("r1", "R1", 90, {"1": (80, 20), "2": (100, 20)}),
             part("r2", "R2", 90, {"1": (100, 60), "2": (80, 40)})]
    wires = {
        # The grouped wire: U1.2-(50,10)-C1.2, plus U1.3 and R1.1/R2.2 joined at a T on the vertical leg.
        "wg": {"PrimitiveId": "wg", "Net": "", "Line": [[10, 10, 50, 10, 50, 30], [10, 20, 50, 20],
                                                         [50, 20, 80, 20, 80, 40]], "PrimitiveLock": False, "GroupId": ""},
        "w2": {"PrimitiveId": "w2", "Net": "", "Line": [100, 20, 100, 60], "PrimitiveLock": False, "GroupId": ""},
        "w3": {"PrimitiveId": "w3", "Net": "SIG", "Line": [10, 0, 0, 0], "PrimitiveLock": False, "GroupId": ""},
    }
    return {"components": {c["PrimitiveId"]: c for c, _ in parts},
            "pinRows": {c["PrimitiveId"]: rows for c, rows in parts}, "wires": wires}


def netlist(state):
    """Pin nets as the editor would export them: wire net name, else an automatic name, else ''."""
    wires = {wid: {"segments": wire_split.observed_segments(w["Line"]), "net": w.get("Net") or ""}
             for wid, w in state["wires"].items()}
    groups, names, wired = wire_split.connectivity(state, wires, detail=True)
    auto, pins = {}, {}
    for key in sorted(groups):
        root = groups[key]
        if root in names:
            pins[key] = names[root]
        elif root in wired:
            pins[key] = auto.setdefault(root, f"$1N{len(auto) + 1}")
        else:
            pins[key] = ""
    return pins


def make_state(w=None):
    w = copy.deepcopy(w or world())
    st = {"context": dict(CTX), "components": w["components"], "wires": w["wires"], "pinRows": w["pinRows"],
          "texts": {}, "coverage": {"texts": "complete", "pinRows": "complete", "nc": "complete"}}
    st["pins"] = netlist(st)
    return st


def request(**changes):
    spec = {"wire": "wg", "locked": False,
            "expectedSegments": [[10, 10, 50, 10], [50, 10, 50, 30], [10, 20, 50, 20], [50, 20, 80, 20], [80, 20, 80, 40]],
            "expectedPins": ["U1.2", "C1.2", "U1.3", "R1.1", "R2.2"],
            "retain": [[10, 10, 50, 10], [50, 10, 50, 30]],
            "replace": [{"line": [10, 20, 80, 20, 80, 40], "net": None}],
            "expectedGroups": [["U1.2", "C1.2"], ["U1.3", "R1.1", "R2.2"]]}
    spec.update(changes)
    return spec


def preview(state, spec):
    def rpc(op, **kw):
        if op == "info":
            return {"context": dict(CTX), "doc": dict(DOC)}
        if op == "sheet_state":
            return copy.deepcopy(state)
        raise AssertionError("unexpected rpc " + op)
    return sheet_edit.preview(rpc, "wire-split", spec)


def simulate_apply(state, plan):
    """Apply the plan steps to a copy of the state as the editor would, then re-export the netlist."""
    after = copy.deepcopy(state)
    for i, step in enumerate(plan["steps"]):
        if step["op"] == "wire.modify":
            after["wires"][step["id"]]["Line"] = step["set"]["line"]
        elif step["op"] == "wire.create":
            after["wires"][f"new{i}"] = {"PrimitiveId": f"new{i}", "Net": step["net"] or "", "Line": step["line"],
                                         "PrimitiveLock": False, "GroupId": ""}
    after["pins"] = netlist(after)
    return after


def key(ref, number):
    return wire_split.pin_key(ref, number)


def groups_of(pins, keys):
    by = {}
    for k in keys:
        by.setdefault(pins[k], set()).add(k)
    return sorted(sorted(g) for g in by.values())


class WireSplitPlan(unittest.TestCase):
    def test_documented_topology_split_yields_exact_groups(self):
        # Mirrors the documented topology: two groups U.2+C.2 and U.3+R1.1+R2.2 crossing without a junction.
        state = make_state()
        five = [key("U1", "2"), key("C1", "2"), key("U1", "3"), key("R1", "1"), key("R2", "2")]
        self.assertEqual(len({state["pins"][k] for k in five}), 1)  # one grouped net before the split
        plan = preview(state, request())
        self.assertEqual(set(plan), sheet_edit.PLAN_KEYS)
        self.assertEqual(plan["expect"]["unchanged"], "all-other")
        self.assertEqual([s["op"] for s in plan["steps"]], ["wire.modify", "wire.create"])
        self.assertEqual(plan["steps"][0]["set"], {"line": [[10, 10, 50, 10], [50, 10, 50, 30]]})
        self.assertEqual(plan["steps"][1], {"op": "wire.create", "line": [10, 20, 80, 20, 80, 40], "net": None,
                                            "allowContacts": [[10, 20], [80, 20], [80, 40]]})
        review = plan["review"]
        self.assertEqual(review["retained"], [[10, 10, 50, 10], [50, 10, 50, 30]])
        self.assertEqual(sorted(review["removed"]), [[10, 20, 50, 20], [50, 20, 80, 20], [80, 20, 80, 40]])
        self.assertEqual(review["replacements"][0]["group"], ["R1.1", "R2.2", "U1.3"])
        self.assertEqual(review["crossingsWithoutJunction"], [{"at": [50, 20], "replacement": 0, "with": "wg"}])
        self.assertEqual(plan["expect"]["groups"], [[key("U1", "2"), key("C1", "2")],
                                                    [key("U1", "3"), key("R1", "1"), key("R2", "2")]])
        after = simulate_apply(state, plan)
        self.assertEqual(groups_of(after["pins"], five),
                         sorted([sorted([key("U1", "2"), key("C1", "2")]),
                                 sorted([key("U1", "3"), key("R1", "1"), key("R2", "2")])]))
        self.assertEqual(sheet_edit.verify_state(plan, after)["state"], "verified")

    def test_interior_crossing_does_not_connect(self):
        state = make_state()
        joined = [["U1.2", "C1.2", "U1.3", "R1.1", "R2.2"]]
        with self.assertRaisesRegex(ValueError, "simulated connectivity differs"):
            preview(state, request(expectedGroups=joined))
        # Direct check of the simulation: a crossing at (50, 20) is not a junction.
        wires = {"a": {"segments": wire_split.proposed_segments([10, 10, 50, 10, 50, 30]), "net": ""},
                 "b": {"segments": wire_split.proposed_segments([10, 20, 80, 20]), "net": ""}}
        groups = wire_split.connectivity(state, wires)
        self.assertNotEqual(groups[key("U1", "2")], groups[key("U1", "3")])
        self.assertEqual(groups[key("U1", "2")], groups[key("C1", "2")])
        # A T on the interior does join (the documented original fault).
        wires["b"] = {"segments": wire_split.proposed_segments([10, 20, 50, 20]), "net": ""}
        groups = wire_split.connectivity(state, wires)
        self.assertEqual(groups[key("U1", "2")], groups[key("U1", "3")])

    def test_endpoint_on_unintended_pin_refused(self):
        state = make_state()
        # The U1.3 branch ends on C1.2, which belongs to the other group.
        bad = request(replace=[{"line": [10, 20, 30, 20, 30, 30, 50, 30], "net": None}])
        with self.assertRaisesRegex(ValueError, "unintended contact: replacement 0 touches C1.2 outside its group"):
            preview(state, bad)
        # A vertex on the retained wire interior or an unrelated pin is refused too.
        for line, why in [([10, 20, 50, 20, 80, 20, 80, 40], "unintended contact at 50,20 with wire wg"),
                          ([10, 20, 80, 20, 80, 40, 100, 40, 100, 20], "outside its group|not an expected pin"),
                          ([10, 20, 120, 20, 120, 40, 80, 40], "passes over pin R1.1")]:
            with self.subTest(line=line):
                with self.assertRaisesRegex(ValueError, why):
                    preview(state, request(replace=[{"line": line, "net": None}]))

    def test_stale_segments_lock_or_pins_refused(self):
        state = make_state()
        cases = [
            (request(expectedSegments=[[10, 10, 50, 10], [50, 10, 50, 30]]), "stale wire segments"),
            (request(locked=True), "stale lock state"),
            (request(expectedPins=["U1.2", "C1.2", "U1.3", "R1.1"],
                     expectedGroups=[["U1.2", "C1.2"], ["U1.3", "R1.1"]]), "stale pin membership"),
            (request(retain=[[10, 10, 50, 10], [0, 0, 0, 10]]), "not a subset"),
            (request(wire="missing"), "wire not found"),
        ]
        for spec, why in cases:
            with self.subTest(why=why), self.assertRaisesRegex(ValueError, why):
                preview(state, spec)
        moved = make_state()
        moved["wires"]["wg"]["Line"][2] = [50, 20, 80, 20, 80, 50]
        with self.assertRaisesRegex(ValueError, "stale wire segments"):
            preview(moved, request())
        locked = make_state()
        locked["wires"]["wg"]["PrimitiveLock"] = True
        with self.assertRaisesRegex(ValueError, "locked"):
            preview(locked, request(locked=True))
        partial = make_state()
        partial["coverage"]["pinRows"] = "partial"
        with self.assertRaisesRegex(ValueError, "pin positions incomplete"):
            preview(partial, request())

    def test_unrelated_wires_and_placements_unchanged(self):
        state = make_state()
        plan = json.loads(json.dumps(preview(state, request())))
        self.assertEqual({s.get("id") for s in plan["steps"]} - {None}, {"wg"})
        after = simulate_apply(state, plan)
        self.assertEqual(sheet_edit.verify_state(plan, after)["state"], "verified")
        for label, mutate in [("wire", lambda a: a["wires"]["w2"].update(Line=[100, 20, 100, 70])),
                              ("placement", lambda a: a["components"]["r2"].update(X=95)),
                              ("extra wire", lambda a: a["wires"].update(stray={"PrimitiveId": "stray", "Net": "",
                                                                                  "Line": [0, 90, 10, 90]}))]:
            with self.subTest(label):
                changed = copy.deepcopy(after)
                mutate(changed)
                result = sheet_edit.verify_state(plan, changed)
                self.assertEqual(result["state"], "failed", label)
                self.assertTrue(result["issues"])
        # Wrong endpoint sets (branch joined to the retained group) fail verification.
        joined = copy.deepcopy(after)
        for k in (key("U1", "3"), key("R1", "1"), key("R2", "2")):
            joined["pins"][k] = joined["pins"][key("U1", "2")]
        self.assertEqual(sheet_edit.verify_state(plan, joined)["state"], "failed")

    def test_partial_result_reported(self):
        plan = preview(make_state(), request())
        verification = {"state": "failed", "issues": ["wire segments differ from the plan"]}
        cases = [
            (["unattempted", "unattempted"], "unchanged"),
            (["completed", "unattempted"], "retained_only_branch_missing"),
            (["completed", "uncertain"], "uncertain"),
            (["uncertain", "unattempted"], "uncertain"),
            (["completed", "completed"], "uncertain"),  # steps done but readback not verified
        ]
        for statuses, state in cases:
            rows = [{"index": i, "op": s["op"], "id": s.get("id"), "status": st}
                    for i, (s, st) in enumerate(zip(plan["steps"], statuses))]
            result = wire_split.interpret_wire_split(plan, rows, verification)
            self.assertEqual(result["state"], state, statuses)
            self.assertEqual(result["retained"]["status"], statuses[0])
            self.assertEqual(result["replacements"][0]["status"], statuses[1])
            if state != "unchanged":
                self.assertIn("Do not retry automatically.", result["recovery"])
        missing = wire_split.interpret_wire_split(
            plan, [{"status": "completed"}, {"status": "unattempted", "error": "expired or changed context"}], verification)
        self.assertEqual(missing["floatingPins"], ["R1.1", "R2.2", "U1.3"])
        self.assertEqual(missing["replacements"][0]["error"], "expired or changed context")
        done = wire_split.interpret_wire_split(plan, [{"status": "completed"}] * 2, {"state": "verified"})
        self.assertEqual((done["state"], done["recovery"]), ("split", []))
        self.assertEqual(sheet_edit.outcome([{"status": "completed"}, {"status": "unattempted"}], ["failed"]), "partial")

    def test_request_validation_and_idempotent_prepare(self):
        spec = request()
        self.assertEqual(wire_split.prepare_wire_split(None, spec), wire_split.prepare_wire_split(None, wire_split.prepare_wire_split(None, spec)))
        for bad, why in [(dict(spec, extra=1), "needs exactly"),
                         (request(replace=[{"line": [0, 0, 5, 5], "net": None}]), "orthogonal"),
                         (request(replace=[]), "at least one replacement"),
                         (request(expectedGroups=[["U1.2", "C1.2"]]), "partition")]:
            with self.subTest(why=why), self.assertRaisesRegex(ValueError, why):
                wire_split.prepare_wire_split(None, bad)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "split.json"
            path.write_text(json.dumps({k: v for k, v in spec.items() if k != "wire"}), encoding="utf-8")
            args = argparse.Namespace(wire_id="wg", spec=str(path))
            self.assertEqual(wire_split.request_from_wire_split(args), wire_split.prepare_wire_split(None, spec))
            path.write_text(json.dumps(dict(spec, wire="other")), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "differs from the wire_id"):
                wire_split.request_from_wire_split(args)

    def test_native_packed_lines_are_read_as_pairs(self):
        self.assertEqual(wire_split.observed_segments([10, 0, 50, 0, 50, 0, 90, 0]),
                         [((10, 0), (50, 0)), ((50, 0), (90, 0))])
        self.assertEqual(wire_split.observed_segments([[10, 0, 50, 0, 50, 30]]), [((10, 0), (50, 0)), ((50, 0), (50, 30))])


if __name__ == "__main__":
    unittest.main()
