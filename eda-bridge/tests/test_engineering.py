"""Synthetic library observations only. Never contacts an editor or supplier."""
from copy import deepcopy
import unittest
from unittest.mock import Mock

import engineering as e


def operating(lo=2, hi=5):
    return dict(name="supply", min=lo, max=hi, unit="V", conditions="nominal test")


def device():
    sym = dict(uuid="symbol", libraryUuid="symbol-lib")
    fp = dict(uuid="footprint", libraryUuid="fp-lib")
    item = dict(uuid="device", libraryUuid="dev-lib", subPartNames=[],
                association=dict(symbol=sym, footprints=[dict(uuid="other", libraryUuid="fp-lib"),
                                                         dict(fp, isPrimary=True)]),
                property=dict(manufacturer="Example", manufacturerId="EX-A", supplierId="C000"))
    pins = [dict(number="1", name="IN", role="signal"), dict(number="2", name="NC", role="nc"),
            dict(number="3", name="EP", role="ep", padCount=2, net="GND")]
    pads = [dict(padNumber=n, x=i*20, y=0, width=8, height=8, rotation=0)
            for i, n in enumerate(["1", "2", "3", "3"])]
    identity = dict(manufacturer="Example", orderCode="EX-A", package="EX3")
    return dict(identity, lcscId="C000", uuid=item["uuid"], libraryUuid=item["libraryUuid"],
                item=item, datasheet=dict(identity, revision="test", url="https://example.invalid/test",
                                          locator="Table 1", pins=pins, limits=[operating()]),
                symbols=[dict(sym, fullBBox=dict(minX=-10, minY=-10, maxX=10, maxY=10),
                              pins=[dict(pinNumber=p["number"], pinName=p["name"], x=10*i-10, y=0)
                                    for i, p in enumerate(pins)])],
                footprint=dict(fp, pads=[dict(pad, padId=str(i)) for i, pad in enumerate(pads)]),
                footprintReview=dict(fp, package=identity["package"], pads=pads))


def split():
    d = device()
    d["item"]["subPartNames"] = ["A", "B"]
    a = d["symbols"][0]
    b = dict(a, subPartName="B", pins=[a["pins"].pop()])
    a["subPartName"] = "A"
    d["symbols"].append(b)
    for pin, unit in zip(d["datasheet"]["pins"], "AAB"):
        pin["unit"] = unit
    return d


def spec():
    d = device()
    part = dict(ref="U1", page="sheet", libraryUuid=d["libraryUuid"], uuid=d["uuid"],
                device=d, bounds=[-10, -10, 10, 10],
                pins=[dict(number=p["pinNumber"], name=p["pinName"], nc=p["pinName"] == "NC",
                           x=p["x"], y=p["y"]) for p in d["symbols"][0]["pins"]])
    existing = dict(ref="J1", page="sheet", pins=[dict(number="1", nc=False, net=""),
                                                 dict(number="2", nc=False, net="GND")])
    calc = dict(formula="v * i", inputs=dict(v=4, i=0.1), conditions="supply high",
                tolerance="included in maximum i", unit="W", result=0.4,
                limit=0.5, comparison="<=", margin=0.1)
    return dict(parts=[part], existing=[existing], requirements=[dict(operating(3, 4), ref="U1")],
                calculations=[calc], unresolved=[],
                connections=[{"page": "sheet", "net": "GND", "from": "U1.3", "to": "J1.2"},
                             {"page": "sheet", "net": "IN", "from": "J1.1", "to": "U1.1"}])


class DeviceTests(unittest.TestCase):
    def test_keywords_and_lcsc(self):
        rpc = Mock(return_value=[dict(name="Example", uuid="id", libraryUuid="lib")])
        self.assertEqual(e.search(rpc, "EX-A")["outcome"], "verified")
        rpc.assert_called_with("call", path="lib_Device.search", args=["EX-A"])
        e.search(rpc, "C000")
        rpc.assert_called_with("call", path="lib_Device.getByLcscIds", args=[["C000"], None, True])
        self.assertEqual(e.search(rpc, ["bad"])["outcome"], "failed")
        rpc.side_effect = SystemExit("unavailable")
        self.assertEqual(e.search(rpc, "C000")["outcome"], "incomplete")

    def test_runtime_split_and_alternate(self):
        d = split()
        rpc = Mock(side_effect=[d["item"], *d["symbols"], d["footprint"]])
        result = e.inspect_device(rpc, d)
        self.assertEqual(result["outcome"], "verified", result)
        self.assertEqual(result["padCounts"]["3"], 2)
        self.assertEqual([call.kwargs["args"] for call in rpc.call_args_list], [
            ["device", "dev-lib"], ["symbol", "symbol-lib", "A"],
            ["symbol", "symbol-lib", "B"], ["footprint", "fp-lib"]])

    def test_geometry_failure_invalidates_prior_evidence(self):
        d = device()
        for unavailable in (None, SystemExit("blocked"), TimeoutError()):
            rpc = Mock(side_effect=[d["item"], unavailable, d["footprint"]])
            result = e.inspect_device(rpc, d)
            self.assertEqual(result["outcome"], "incomplete")
            self.assertEqual(result["device"]["symbols"], [])
            self.assertEqual(len(d["symbols"]), 1)

    def test_single_unit_geometry_omits_unit_name(self):
        d = device()
        d["item"]["subPartNames"] = ["R.1"]
        for pin in d["datasheet"]["pins"]:
            pin["unit"] = "R.1"
        rpc = Mock(side_effect=[d["item"],d["symbols"][0],d["footprint"]])
        self.assertEqual(e.inspect_device(rpc, d)["outcome"], "verified")

    def test_swapped_runtime_units(self):
        d = split()
        rpc = Mock(side_effect=[d["item"], *reversed(d["symbols"]), d["footprint"]])
        self.assertEqual(e.inspect_device(rpc, d)["outcome"], "failed")

    def test_missing_unit_or_provenance(self):
        d = split()
        d["symbols"].pop()
        self.assertEqual(e.check_device(d)["outcome"], "incomplete")
        for key in ("revision", "locator", "url"):
            d = device()
            del d["datasheet"][key]
            self.assertEqual(e.check_device(d)["outcome"], "incomplete")

    def test_bad_evidence(self):
        for change in (
                lambda d: d.update(orderCode="EX-B"),
                lambda d: d["item"]["property"].update(manufacturerId="EX"),
                lambda d: d["datasheet"].update(package="EX4"),
                lambda d: d["footprintReview"].update(uuid="other"),
                lambda d: d["footprint"]["pads"][0].update(x=200),
                lambda d: d["footprint"]["pads"][0].update(padId="1"),
                lambda d: d["item"]["association"]["footprints"][0].update(isPrimary=True),
                lambda d: d["footprint"].update(libraryUuid="bad"),
                lambda d: d["symbols"][0]["pins"][0].update(pinName="OUT"),
                lambda d: d["symbols"][1]["pins"][0].update(pinNumber="1"),
                lambda d: d["datasheet"]["pins"][-1].update(padCount=1),
                lambda d: d["datasheet"]["pins"][-1].update(unit="A"),
                lambda d: d["datasheet"]["pins"][1].update(role="signal")):
            d = split()
            change(d)
            self.assertEqual(e.check_device(d)["outcome"], "failed", change)

    def test_rank_by_eligibility_first(self):
        quote = dict(supplier="LCSC", id="C000", orderCode="EX-A", price=1, currency="USD",
                     timestamp="2025-01-03T00:00:00Z", stock=40, quantity=20,
                     url="https://example.invalid/fixture")
        good = dict(device=device(), quote=quote, inProject=False, newBomLines=2)
        cheap = deepcopy(good)
        cheap["quote"]["price"] = 0.01
        cheap["device"]["datasheet"]["limits"] = [operating(2, 3.3)]
        unknown = dict(good, quote=dict(quote, stock=None), newBomLines=0)
        reuse = dict(unknown, inProject=True)
        result = e.rank_candidates([operating(3, 4)], [cheap, good, unknown, reuse, dict(good, newBomLines=1)])
        self.assertEqual([x["index"] for x in result["ranked"]], [3, 4, 1, 2])
        self.assertEqual(result["ranked"][0]["sourcing"], "unknown")
        self.assertEqual(result["excluded"][0]["outcome"], "failed")


class SpecTests(unittest.TestCase):
    def test_verified(self):
        s = spec()
        result = e.validate_spec(s)
        self.assertEqual(result["outcome"], "verified", result)
        snapshot = dict(coverage="complete", pages=[
            dict(id="sheet", coverage="complete", components=s.pop("existing"))])
        self.assertEqual(e.validate_spec(s, snapshot)["outcome"], "verified")
        snapshot["pages"][0]["coverage"] = "partial"
        self.assertEqual(e.validate_spec(s, snapshot)["outcome"], "incomplete")

    def test_split_units_and_pin_intent(self):
        s = spec()
        a = s["parts"][0]
        a.update(device=split(), ref="U1A", physicalRef="U1", subPart="A")
        b = dict(a, ref="U1B", subPart="B", pins=[a["pins"].pop()])
        s["parts"].append(b)
        s["connections"][0]["from"] = "U1B.3"
        s["connections"][1]["to"] = "U1A.1"
        self.assertEqual(e.validate_spec(s)["outcome"], "verified")
        s["connections"].pop()
        self.assertEqual(e.validate_spec(s)["outcome"], "incomplete")
        a["pins"][0]["unusedReason"] = "Intentional in this synthetic test"
        self.assertEqual(e.validate_spec(s)["outcome"], "verified")

    def test_mismatch(self):
        for change in (
                lambda s: s["parts"][0].update(uuid="different"),
                lambda s: s["parts"][0]["pins"][0].update(x=1),
                lambda s: s["parts"][0].update(bounds=[-1, -1, 1, 1]),
                lambda s: s["parts"][0]["device"]["datasheet"]["pins"][2].update(net="VCC"),
                lambda s: s["connections"][0].update(to="U1.2"),
                lambda s: s["connections"][1].update(to="J1.2"),
                lambda s: s["connections"][1].update(page="other"),
                lambda s: s["requirements"][0].update(max=6),
                lambda s: s["calculations"][0].update(margin=0.2),
                lambda s: s["calculations"][0].update(limit=0.3, margin=-0.1),
                lambda s: s["calculations"][0].update(formula="abs(v)")):
            s = spec()
            change(s)
            self.assertEqual(e.validate_spec(s)["outcome"], "failed", change)

    def test_incomplete(self):
        for change in (lambda s: s["connections"].pop(0),
                       lambda s: s.update(unresolved=["termination"]),
                       lambda s: s.pop("requirements"),
                       lambda s: s.pop("calculations"),
                       lambda s: s["requirements"][0].update(unit="mV")):
            s = spec()
            change(s)
            self.assertEqual(e.validate_spec(s)["outcome"], "incomplete", change)


class FootprintReadTests(unittest.TestCase):
    def test_inspect_device_footprint_failure_recorded_missing(self):
        d = device()
        # Bound library has no entry and the project library fails: recorded, never silently dropped.
        rpc = Mock(side_effect=[d["item"], d["symbols"][0], None, SystemExit("call failed: timeout after 70.0s")])
        result = e.inspect_device(rpc, d)
        self.assertEqual(result["outcome"], "incomplete")
        self.assertIn("footprint geometry", result["missing"])
        self.assertNotIn("footprint", result["device"])
        read = result["footprintRead"]
        self.assertEqual([(c["source"], c["geometry"]) for c in read["candidates"]],
                         [("supplier-library", "not_found"), ("project", "timeout")])
        self.assertEqual(read["resolved"]["source"], "unresolved")
        # A project-library copy is found and labelled; the binding stays the device's own.
        rpc = Mock(side_effect=[d["item"], d["symbols"][0], None, d["footprint"]])
        result = e.inspect_device(rpc, d)
        self.assertEqual(result["outcome"], "verified", result)
        self.assertEqual(result["footprintRead"]["resolved"]["source"], "project")
        self.assertEqual(result["device"]["footprint"]["libraryUuid"], "fp-lib")
        self.assertEqual([c.kwargs["args"] for c in rpc.call_args_list][-2:],
                         [["footprint", "fp-lib"], ["footprint", "project"]])
