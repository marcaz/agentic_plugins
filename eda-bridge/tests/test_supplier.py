"""Synthetic ERC findings, snapshots and listings only. Never contacts an editor or supplier."""
import copy
import json
import unittest
from unittest.mock import Mock

import supplier


def part(pid, ref, code, footprint="fp", library="lib", device="dev"):
    return dict(id=pid, ref=ref, uuid=device, libraryUuid="devlib", footprint=footprint, footprintLibrary=library,
                orderCode=code, supplier="ExampleSupplier", supplierId="C100", manufacturer="Example",
                properties={"Supplier Footprint": "0402"}, pins=[])


def snapshot():
    return dict(project="p", pages=[dict(id="page", components=[part("c1", "C1", "EX-1"),
                                                                 part("c2", "C2", "EX-2", "fp-custom", "project")])])


def erc():
    group = dict(type="warn", rule="ATTRMATCHCODE", category=["Attributes"],
                 primitives=[dict(primitiveId="c1", sheet="page"), dict(primitiveId="c2-e3", sheet="page"),
                             dict(primitiveId="gone")])
    other = dict(type="error", rule="CHECKFLOATPIN", category=["Pins"], primitives=[dict(primitiveId="c1-e1")])
    fatal = dict(type="fatalError", rule="DUPLICATE", category=[], primitives=[dict(primitiveId="c2")])
    return dict(outcome="violations", findings=[group, other, fatal], context={"page": "page"})


LISTING = {"C100": {"state": "found", "rows": [dict(uuid="dev", libraryUuid="devlib", name="cap",
                                                    footprint=dict(name="0402", uuid="fp", libraryUuid="lib"),
                                                    otherProperty={"Manufacturer Part": "EX-1",
                                                                   "Supplier Footprint": "0402"})]}}


class Supplier(unittest.TestCase):
    def test_attrmatchcode_preserved_with_designators(self):
        result = supplier.annotate(erc(), snapshot(), LISTING)
        self.assertEqual(result["findings"], erc()["findings"])
        self.assertEqual(len(result["supplierWarnings"]), 1)
        warning = result["supplierWarnings"][0]
        self.assertEqual((warning["rule"], warning["type"]), ("ATTRMATCHCODE", "warn"))
        self.assertEqual(warning["designators"], ["C1", "C2", "unknown"])
        self.assertEqual(warning["primitives"], erc()["findings"][0]["primitives"])
        rows = {r["designator"]: r for r in warning["comparison"]}
        self.assertEqual(rows["C1"]["fields"]["orderCode"]["status"], "match")
        self.assertEqual(rows["C2"]["fields"]["orderCode"],
                         {"installed": "EX-2", "listing": "EX-1", "status": "differs"})
        self.assertEqual(rows["C2"]["fields"]["package"]["status"], "match")
        self.assertEqual((rows["C1"]["customFootprint"], rows["C2"]["customFootprint"]), (False, True))
        # Designators reported by the native finding itself are used directly.
        named = erc()
        named["findings"][0]["primitives"] = [dict(primitiveId="x", designator="U1")]
        self.assertEqual(supplier.annotate(named)["supplierWarnings"][0]["designators"], ["U1"])
        self.assertEqual(supplier.annotate(dict(outcome="violations", findings=[
            dict(type="warn", rule="ATTRMATCHFOOTPRINT", primitives=[])]))["supplierWarnings"][0]["designators"],
            ["unknown"])

    def test_inferred_cause_labelled(self):
        warning = supplier.annotate(erc(), snapshot(), LISTING)["supplierWarnings"][0]
        cause = warning["inferredCause"]
        self.assertEqual(cause["label"], "inferred")
        self.assertIn("C2: installed order code differs from the supplier listing", cause["text"])
        self.assertIn("custom or replaced footprint", cause["text"])
        self.assertIn("share a device but carry different order codes", cause["text"])
        # Without any evidence there is no cause, not an invented one.
        self.assertIsNone(supplier.annotate(erc())["supplierWarnings"][0]["inferredCause"])

    def test_counts_by_severity(self):
        counts = supplier.annotate(erc())["counts"]
        self.assertEqual(counts["bySeverity"], {"fatalError": 1, "error": 1, "warn": 1})
        self.assertEqual((counts["total"], counts["supplierWarnings"], counts["complete"]), (3, 1, True))
        self.assertEqual(counts["byRule"], {"ATTRMATCHCODE": 1, "CHECKFLOATPIN": 1, "DUPLICATE": 1})
        partial = supplier.annotate(dict(outcome="incomplete", findings=[], error="broken"))
        self.assertEqual((partial["counts"]["total"], partial["counts"]["complete"]), (0, False))
        self.assertEqual(partial["outcome"], "incomplete")

    def test_nothing_suppressed_or_modified(self):
        source, shot, listing = erc(), snapshot(), copy.deepcopy(LISTING)
        frozen = json.dumps([source, shot, listing], sort_keys=True)
        result = supplier.annotate(source, shot, listing)
        self.assertEqual(json.dumps([source, shot, listing], sort_keys=True), frozen)
        for key in source:
            self.assertEqual(result[key], source[key], key)
        self.assertEqual(set(result) - set(source), {"counts", "supplierWarnings", "supplierData"})
        result["findings"].clear()
        self.assertEqual(len(source["findings"]), 3)

    def test_unknown_listing(self):
        for listings in (None, {}, {"C100": "unknown"}, {"C100": {"state": "found", "rows": []}}):
            warning = supplier.annotate(erc(), snapshot(), listings)["supplierWarnings"][0]
            rows = {r["designator"]: r for r in warning["comparison"]}
            self.assertEqual(rows["C1"]["listing"], "unknown", listings)
            self.assertEqual({f["status"] for f in rows["C1"]["fields"].values()}, {"unknown"})
            self.assertEqual(rows["C1"]["customFootprint"], "unknown")
        self.assertEqual(supplier.annotate(erc())["supplierWarnings"][0]["comparison"], "unknown")
        two = {"C100": [LISTING["C100"]["rows"][0]] * 2}
        rows = supplier.annotate(erc(), snapshot(), two)["supplierWarnings"][0]["comparison"]
        self.assertEqual(rows[0]["listing"], "ambiguous")
        self.assertEqual(rows[0]["fields"]["orderCode"]["status"], "unknown")
        # A listing without the unconfirmed otherProperty keys is unknown, never equal.
        bare = {"C100": [dict(uuid="dev", libraryUuid="devlib")]}
        row = supplier.annotate(erc(), snapshot(), bare)["supplierWarnings"][0]["comparison"][0]
        self.assertEqual((row["fields"]["orderCode"]["status"], row["fields"]["device"]["status"]),
                         ("unknown", "match"))
        rpc = Mock(side_effect=[[], SystemExit("call failed"), {"x": 1}, [dict(uuid="d")]])
        live = supplier.listings_live(rpc, ["C1", "C2", "C3", "C4"])
        self.assertEqual(live, {"C1": {"state": "not_found", "rows": []}, "C2": "unknown", "C3": "unknown",
                                "C4": {"state": "found", "rows": [dict(uuid="d")]}})
        rpc.assert_any_call("call", path="lib_Device.getByLcscIds", args=["C1", None, True])
