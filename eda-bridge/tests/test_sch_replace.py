"""EB-001 device replacement preview and guarded attribute/footprint plan. Synthetic data only."""
import argparse
import copy
import json
import tempfile
import unittest
from pathlib import Path

import sch_replace
import sheet_edit

CTX = dict(project="proj", pcb="page1", type=1, tab="page1@proj", session="s1")
DOC = dict(uuid="page1", documentType=1, parentProjectUuid="proj", tabId="page1@proj")


def key(ref, number):
    return json.dumps([ref, number], separators=(",", ":"))


def make_state():
    u1 = {"PrimitiveId": "u1", "ComponentType": "part", "Designator": "U1", "UniqueId": "uid-u1", "X": 100, "Y": 200,
          "Rotation": 90, "Mirror": False, "AddIntoBom": True, "AddIntoPcb": True,
          "Component": {"uuid": "dev-old", "libraryUuid": "lib-a", "name": "Regulator A"},
          "Symbol": {"uuid": "sym-old", "libraryUuid": "lib-a"}, "Footprint": {"uuid": "fp-old", "libraryUuid": "lib-a"},
          "SubPartName": "", "Name": "Regulator A", "Manufacturer": "Example Co", "ManufacturerId": "EX-100",
          "Supplier": "LCSC", "SupplierId": "C000001", "PrimitiveLock": False, "GroupId": ""}
    r1 = dict(u1, PrimitiveId="r1", Designator="R1", UniqueId="uid-r1", X=300, Name="Resistor", ManufacturerId="RS-1")
    rows = [{"PrimitiveId": "u1p" + n, "PinNumber": n, "PinName": name, "X": x, "Y": 210, "NoConnected": False}
            for n, name, x in (("1", "IN", 90), ("2", "OUT", 110), ("3", "GND", 100))]
    return {"context": dict(CTX), "components": {"u1": u1, "r1": r1}, "wires": {},
            "pins": {key("U1", "1"): "VIN", key("U1", "2"): "VOUT", key("U1", "3"): "GND",
                     key("R1", "1"): "VOUT", key("R1", "2"): ""},
            "pinRows": {"u1": rows, "r1": [{"PrimitiveId": "r1p1", "PinNumber": "1", "PinName": "A", "X": 290, "Y": 200,
                                            "NoConnected": False},
                                           {"PrimitiveId": "r1p2", "PinNumber": "2", "PinName": "B", "X": 310, "Y": 200,
                                            "NoConnected": False}]},
            "texts": {}, "coverage": {"texts": "complete", "pinRows": "complete", "nc": "complete"}}


PADS = [{"padNumber": "1", "x": -10, "y": 0, "rotation": 0, "width": 8, "height": 12, "layerIds": [1]},
        {"padNumber": "2", "x": 10, "y": 0, "rotation": 0, "width": 8, "height": 12, "layerIds": [1]},
        {"padNumber": "3", "x": 0, "y": 20, "rotation": 0, "width": 8, "height": 12, "layerIds": [1]}]


class Library:
    """Read-only library calls of a synthetic target device."""
    def __init__(self, pin3="GND"):
        self.device = {"uuid": "dev-new", "libraryUuid": "lib-sys", "name": "Regulator B", "subPartNames": [],
                       "property": {"manufacturer": "Other Co", "manufacturerId": "OC-200", "supplier": "LCSC",
                                    "supplierId": "C000002"},
                       "association": {"symbol": {"uuid": "sym-new", "libraryUuid": "lib-sys"},
                                       "footprint": {"uuid": "fp-new", "libraryUuid": "lib-sys"}}}
        self.pins = [{"pinNumber": "1", "pinName": "IN", "x": -10, "y": 0}, {"pinNumber": "2", "pinName": "OUT", "x": 10, "y": 0},
                     {"pinNumber": "3", "pinName": pin3, "x": 0, "y": 10}]
        self.pads = copy.deepcopy(PADS)
        self.calls = []

    def __call__(self, path, args):
        self.calls.append(path)
        if path == "lib_Device.get":
            return copy.deepcopy(self.device) if args == ["dev-new", "lib-sys"] else None
        if path == "lib_Symbol.getGeometry":
            return {"uuid": "sym-new", "pins": copy.deepcopy(self.pins)}
        if path == "lib_Footprint.getGeometry":
            return {"uuid": "fp-new", "pads": copy.deepcopy(self.pads)}
        raise AssertionError(path)


def rpc_for(state, library):
    def rpc(op, **kw):
        if op == "info":
            return {"context": dict(CTX), "doc": dict(DOC)}
        if op == "sheet_state":
            return copy.deepcopy(state)
        if op == "call":
            return library(kw["path"], kw["args"])
        raise AssertionError("unexpected rpc " + op)
    return rpc


def request(**changes):
    r = {"designator": "U1", "libraryUuid": "lib-sys", "deviceUuid": "dev-new", "symbol": "keep", "footprint": "keep",
         "pinMap": None, "installedPcb": None}
    r.update(changes)
    return r


def preview(state=None, library=None, **changes):
    plan = sheet_edit.preview(rpc_for(state or make_state(), library or Library()), "device-replace", request(**changes))
    return json.loads(json.dumps(plan, ensure_ascii=False))


def installed(rotation=90, layer=1, quarter=0):
    """Board pads of an installed footprint whose local pads are the target pads turned by `quarter`."""
    comp = {"designator": "U1", "x": 1000, "y": 500, "rotation": rotation, "layer": layer}
    pads = []
    for p in PADS:
        lx, ly = sch_replace._rotate(p["x"], p["y"], quarter)
        if layer == 2:
            lx = -lx
        bx, by = sch_replace._rotate(lx, ly, rotation)
        pads.append({"number": p["padNumber"], "x": comp["x"] + bx, "y": comp["y"] + by})
    return {"component": comp, "pads": pads}


class DeviceReplace(unittest.TestCase):
    def test_preview_old_new_identity_and_retained_symbol(self):
        plan = preview()
        self.assertEqual(set(plan), sheet_edit.PLAN_KEYS)
        self.assertEqual(plan["expect"], {"pins": {}, "groups": [], "unchanged": "all-other"})
        r = plan["review"]
        self.assertEqual(r["old"]["device"], {"uuid": "dev-old", "libraryUuid": "lib-a", "name": "Regulator A"})
        self.assertEqual((r["old"]["manufacturer"], r["old"]["orderCode"], r["old"]["supplierId"]),
                         ("Example Co", "EX-100", "C000001"))
        self.assertEqual(r["new"]["device"], {"uuid": "dev-new", "libraryUuid": "lib-sys", "name": "Regulator B"})
        self.assertEqual((r["new"]["manufacturer"], r["new"]["orderCode"], r["new"]["supplier"], r["new"]["supplierId"]),
                         ("Other Co", "OC-200", "LCSC", "C000002"))
        self.assertEqual(r["new"]["footprint"], {"uuid": "fp-new", "libraryUuid": "lib-sys"})
        self.assertEqual(r["new"]["symbol"], {"uuid": "sym-new", "libraryUuid": "lib-sys"})
        # Retained identity is reported separately from the active order code and the alternate device.
        self.assertEqual(r["retained"], {"symbol": {"uuid": "sym-old", "libraryUuid": "lib-a"}, "subPart": "",
                                         "designator": "U1", "uniqueId": "uid-u1", "x": 100, "y": 200, "rotation": 90,
                                         "mirror": False, "bom": True, "pcb": True,
                                         "deviceReference": {"uuid": "dev-old", "libraryUuid": "lib-a"}})
        self.assertEqual(r["active"], {"orderCode": "OC-200", "supplierId": "C000002"})
        self.assertEqual(r["alternate"], {"device": r["new"]["device"], "linked": False})
        self.assertEqual(r["expectedErc"][0]["rule"], "ATTRMATCHCODE")
        self.assertTrue(r["expectedErc"][0]["inferred"])
        self.assertEqual([(p["number"], p["oldName"], p["newName"], p["x"], p["y"], p["net"], p["status"]) for p in r["pins"]],
                         [("1", "IN", "IN", 90, 210, "VIN", "match"), ("2", "OUT", "OUT", 110, 210, "VOUT", "match"),
                          ("3", "GND", "GND", 100, 210, "GND", "match")])
        self.assertTrue(any("device reference" in limit for limit in r["limits"]))
        self.assertTrue(any("EDA v5" in limit for limit in r["limits"]))
        self.assertEqual(plan["request"]["evidence"]["device"]["state"], "found")

    def test_footprint_choice_keep_vs_adopt(self):
        keep, adopt = preview(), preview(footprint="adopt")
        self.assertEqual(keep["steps"][0]["set"], {"manufacturer": "Other Co", "manufacturerId": "OC-200",
                                                   "supplier": "LCSC", "supplierId": "C000002", "name": "Regulator B"})
        self.assertEqual(adopt["steps"][0]["set"], dict(keep["steps"][0]["set"],
                                                        footprint={"uuid": "fp-new", "libraryUuid": "lib-sys"}))
        self.assertEqual(keep["review"]["choices"], {"symbol": "keep", "footprint": "keep"})
        self.assertEqual(adopt["review"]["choices"], {"symbol": "keep", "footprint": "adopt"})
        self.assertEqual(keep["review"]["footprintAfter"], {"uuid": "fp-old", "libraryUuid": "lib-a"})
        self.assertEqual(adopt["review"]["footprintAfter"], {"uuid": "fp-new", "libraryUuid": "lib-sys"})
        for plan in (keep, adopt):
            self.assertNotIn("symbol", plan["steps"][0]["set"])
        with self.assertRaisesRegex(ValueError, "only --symbol keep"):
            preview(symbol="replace")
        # On 4.1 the footprint switch may be ignored: readback reports it, never assumes it.
        rows = [{"index": 0, "op": "component.modify", "id": "u1", "status": "completed"}]
        failed = {"state": "failed", "issues": ["component u1 footprint not as planned"]}
        item = sch_replace.interpret_device_replace(adopt, rows, failed)
        self.assertEqual(item["readback"]["footprint"], "not_switched")
        self.assertEqual(item["state"], "uncertain")
        self.assertIn("Do not retry automatically.", item["recovery"])

    def test_incompatible_pin_without_mapping_refused(self):
        library = Library(pin3="ADJ")
        with self.assertRaisesRegex(ValueError, r"incompatible pins need an explicit pin map entry.*3 \(renamed\)"):
            preview(library=library)
        library.pins.append({"pinNumber": "4", "pinName": "EP", "x": 0, "y": -10})
        with self.assertRaisesRegex(ValueError, r"4 \(extra-in-target\)"):
            preview(library=library, pinMap={"pins": [{"old": "3", "new": "3", "accept": True}]})
        with self.assertRaisesRegex(ValueError, "incompatible pins"):
            preview(library=library, pinMap={"pins": [{"old": "3", "new": "3", "accept": False},
                                                      {"old": "4", "new": "4", "accept": True}]})
        plan = preview(library=library, pinMap={"pins": [{"old": "3", "new": "3", "accept": True},
                                                         {"old": "4", "new": "4", "accept": True}]})
        pins = {p["number"]: p for p in plan["review"]["pins"]}
        self.assertEqual((pins["3"]["status"], pins["3"]["oldName"], pins["3"]["newName"], pins["3"]["mapped"]),
                         ("renamed", "GND", "ADJ", True))
        self.assertEqual((pins["4"]["status"], pins["4"]["x"], pins["4"]["net"]), ("extra-in-target", None, None))
        library.pins = library.pins[:2]
        with self.assertRaisesRegex(ValueError, r"3 \(missing-in-target\)"):
            preview(library=library)

    def test_non_identity_mapping_refused(self):
        with self.assertRaisesRegex(ValueError, "pin renumbering not supported: 3->4"):
            preview(library=Library(pin3="ADJ"), pinMap={"pins": [{"old": "3", "new": "4", "accept": True}]})
        with self.assertRaisesRegex(ValueError, "pin map"):
            preview(pinMap={"pins": [{"old": "3", "new": "3"}]})

    def test_quarter_turn_displacement(self):
        for layer in (1, 2):
            for quarter in (0, 90, 180, 270):
                with self.subTest(layer=layer, quarter=quarter):
                    d = preview(installedPcb=installed(rotation=90, layer=layer, quarter=quarter))["review"]["padDisplacement"]
                    self.assertEqual(d["status"], "known")
                    self.assertEqual(sorted(d["rotations"]), ["0", "180", "270", "90"])
                    self.assertEqual(d["best"], quarter)
                    self.assertEqual(d["rotations"][str(quarter)]["maxDistance"], 0)
                    self.assertGreater(d["rotations"][str((quarter + 180) % 360)]["maxDistance"], 0)
                    self.assertEqual([p["number"] for p in d["rotations"]["0"]["pads"]], ["1", "2", "3"])
        # The dump reader used by --pcb-dump picks the component and its pads by designator.
        dump = {"coverage": {"components": {"state": "complete"}}, "components": [
            {"PrimitiveId": "pc1", "Designator": "U1", "X": 1000, "Y": 500, "Rotation": 90, "Layer": 1,
             "pads": [{"PadNumber": p["number"], "X": p["x"], "Y": p["y"]} for p in installed(quarter=90)["pads"]]}]}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "dump.json"
            path.write_text(json.dumps(dump), encoding="utf-8")
            args = argparse.Namespace(designator="U1", library_uuid="lib-sys", device_uuid="dev-new", symbol="keep",
                                      footprint="adopt", pin_map=None, pcb_dump=str(path))
            req = sch_replace.request_from_device_replace(args)
        self.assertEqual(req["installedPcb"]["component"]["rotation"], 90)
        plan = sheet_edit.preview(rpc_for(make_state(), Library()), "device-replace", req)
        self.assertEqual(plan["review"]["padDisplacement"]["best"], 90)

    def test_displacement_unknown_without_pcb(self):
        d = preview()["review"]["padDisplacement"]
        self.assertEqual(d["status"], "unknown")
        self.assertIn("no PCB data", d["reason"])
        absent = sch_replace.installed_from_dump({"coverage": {"components": {"state": "partial"}}, "components": []}, "U1")
        d = preview(installedPcb=absent)["review"]["padDisplacement"]
        self.assertEqual(d["status"], "unknown")
        self.assertIn("absent", d["reason"])
        broken = installed()
        broken["pads"][1].pop("x")
        self.assertEqual(preview(installedPcb=broken)["review"]["padDisplacement"]["status"], "unknown")

    def test_apply_step_preserves_identity_fields(self):
        state = make_state()
        plan = preview(state)
        [step] = plan["steps"]
        self.assertEqual((step["op"], step["id"]), ("component.modify", "u1"))
        self.assertEqual(step["before"], state["components"]["u1"])
        for field in sheet_edit.PRESERVED:
            self.assertIn(field, step["before"])
        self.assertEqual(plan["review"]["notCaptured"], [])
        self.assertFalse(set(step["set"]) & {"designator", "uniqueId", "x", "y", "rotation", "addIntoBom", "addIntoPcb"})
        after = copy.deepcopy(state)
        after["components"]["u1"].update(Manufacturer="Other Co", ManufacturerId="OC-200", Supplier="LCSC",
                                         SupplierId="C000002", Name="Regulator B")
        verification = sheet_edit.verify_state(plan, after)
        self.assertEqual(verification["state"], "verified", verification)
        rows = [{"index": 0, "op": "component.modify", "id": "u1", "status": "completed"}]
        item = sch_replace.interpret_device_replace(plan, rows, verification)
        self.assertEqual(item["state"], "attributes_replaced")
        self.assertEqual(item["readback"], {"device": "verified", "deviceReference": "retained", "footprint": "kept",
                                            "netlist": "verified"})
        for field, value in [("Designator", "U9"), ("UniqueId", "uid-x"), ("X", 101), ("AddIntoBom", False),
                             ("AddIntoPcb", False), ("Component", {"uuid": "dev-new", "libraryUuid": "lib-sys"})]:
            with self.subTest(field):
                changed = copy.deepcopy(after)
                changed["components"]["u1"][field] = value
                self.assertEqual(sheet_edit.verify_state(plan, changed)["state"], "failed")
        moved = copy.deepcopy(after)
        moved["pins"][key("U1", "2")] = "OTHER"
        result = sheet_edit.verify_state(plan, moved)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(sch_replace.interpret_device_replace(plan, rows, result)["readback"]["netlist"], "changed")

    def test_stale_replace_plan_rejected(self):
        state, library = make_state(), Library()
        plan = preview(state, library)
        rpc = rpc_for(state, library)
        self.assertEqual(sheet_edit.regenerate(rpc, plan), {k: v for k, v in plan.items() if k != "recovery"})
        edited = copy.deepcopy(state)
        edited["components"]["u1"]["ManufacturerId"] = "EX-101"
        with self.assertRaisesRegex(ValueError, "no longer matches"):
            sheet_edit.regenerate(rpc_for(edited, library), plan)
        changed = Library()
        changed.device["property"]["supplierId"] = "C000003"
        with self.assertRaisesRegex(ValueError, "no longer matches"):
            sheet_edit.regenerate(rpc_for(state, changed), plan)
        # Evidence in a tampered request is never trusted: prepare re-reads the library.
        tampered = copy.deepcopy(plan["request"])
        tampered["evidence"]["device"]["property"]["supplierId"] = "C999999"
        self.assertEqual(sch_replace.prepare_device_replace(rpc, tampered)["evidence"], plan["request"]["evidence"])
        missing = Library()
        missing.device = None
        with self.assertRaisesRegex(ValueError, "missing evidence: target device"):
            preview(library=missing)
        self.assertEqual(set(library.calls), {"lib_Device.get", "lib_Symbol.getGeometry", "lib_Footprint.getGeometry"})


if __name__ == "__main__":
    unittest.main()
