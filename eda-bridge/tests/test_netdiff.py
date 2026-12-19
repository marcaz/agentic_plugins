"""Synthetic EasyEDA JSON netlists only (tests/fixtures/synthetic_netlist_*.json)."""
import copy
import json
from pathlib import Path
import unittest

import netdiff

FIXTURES = Path(__file__).parent / "fixtures"


def load(name):
    return json.loads((FIXTURES / f"synthetic_netlist_{name}.json").read_text(encoding="utf-8"))


def text(data):
    return json.dumps(data, ensure_ascii=False)


def snap(*refs):
    parts = [dict(id="id-" + ref.lower(), ref=ref, pins=[]) for ref in refs]
    return dict(project="p", pages=[dict(id="page", components=parts)])


class NetDiff(unittest.TestCase):
    def setUp(self):
        self.before, self.after = load("before"), load("after")
        self.snap = snap("U1", "C1", "R1")

    def compare(self, before=None, after=None):
        return netdiff.compare(self.snap, self.snap, text(before or self.before), text(after or self.after))

    def test_lost_nondefault_rule_flagged(self):
        result = self.compare()
        self.assertEqual(result["coverage"], "complete")
        rules = result["netRules"]
        self.assertEqual(rules["coverage"], "complete")
        # The heavy-track net was renumbered; its rule did not follow its endpoints.
        self.assertEqual(rules["lost"], [dict(before=dict(net="PWR", rule={"TrackPhysics": "heavy"}),
                                              after=[dict(net="$1N9", rule={"TrackPhysics": ""})])])
        self.assertEqual([(c["before"]["net"], c["after"]["net"]) for c in rules["changed"]], [("PWR", "$1N9")])
        # Default-only rules that follow their endpoints are not reported; a kept rule is not lost.
        kept = copy.deepcopy(self.after)
        kept["designRule"]["netRule"]["$1N9"]["ruleMap"]["TrackPhysics"] = "heavy"
        rules = self.compare(after=kept)["netRules"]
        self.assertEqual((rules["lost"], rules["changed"]), ([], []))
        # A rule naming the default physics entry is a default, not a non-default setting.
        explicit = copy.deepcopy(self.after)
        explicit["designRule"]["netRule"]["$1N9"]["ruleMap"]["TrackPhysics"] = "thin"
        self.assertEqual(len(self.compare(after=explicit)["netRules"]["lost"]), 1)

    def test_altlibs_model_and_supplier_fields_compared(self):
        result = self.compare()
        rows = {r["ref"]: r for r in result["components"]}
        self.assertEqual(sorted(rows), ["C1", "U1"])
        u1, c1 = rows["U1"], rows["C1"]
        self.assertEqual((u1["key"], u1["componentId"], u1["status"]), ("UID-A", "id-u1", "modified"))
        self.assertEqual(u1["fields"]["3D Model Transform"],
                         {"before": "1,1,1,0,0,0,0,0,0", "after": "1,1,1,0,0,90,0,0,0"})
        self.assertEqual(u1["fields"]["altLibs.devices"]["after"][0]["uuid"], "dev-u2")
        self.assertEqual(u1["categories"], ["altLibs", "model", "pins"])
        self.assertEqual(c1["fields"], {"Supplier Part": {"before": "C200", "after": "C201"}})
        self.assertEqual(c1["categories"], ["pins", "supplier"])
        self.assertEqual(result["changed"], True)
        same = netdiff.compare(self.snap, self.snap, text(self.before), text(self.before))
        self.assertEqual((same["components"], same["changed"]), ([], False))
        # Without a snapshot mapping the component ID is null, never guessed.
        self.assertIsNone(netdiff.compare({}, {}, text(self.before), text(self.after))["components"][0]["componentId"])

    def test_unknown_structure_reports_unknown(self):
        broken = copy.deepcopy(self.after)
        broken["designRule"]["netRule"] = []
        future = dict(copy.deepcopy(self.after), version="3.0.0")
        for before, after in ((text(self.before), "not a netlist\n"), (text(self.before), "[]"),
                              (text(self.before), text(future)), (text(self.before), None),
                              (text(self.before), text(broken)), (b"{}", text(self.after))):
            result = netdiff.compare(self.snap, self.snap, before, after)
            self.assertEqual(result["coverage"], "unknown", after)
            self.assertNotEqual(result["netRules"]["lost"], [])
            self.assertTrue(result["issues"])
        mismatch = copy.deepcopy(self.after)
        mismatch["components"]["UID-A"]["props"]["Unique ID"] = "other"
        self.assertEqual(self.compare(after=mismatch)["coverage"], "unknown")
        # A rule on a net that has no endpoints and no successor cannot be followed.
        orphan = copy.deepcopy(self.before)
        orphan["designRule"]["netRule"]["SPARE"] = {"net": "SPARE", "ruleMap": {"TrackPhysics": "heavy"}}
        result = self.compare(before=orphan)
        self.assertEqual(result["coverage"], "unknown")
        self.assertEqual(result["changed"], "unknown")

    def test_not_supplied_without_netlists(self):
        self.assertEqual(netdiff.compare(self.snap, self.snap, None, None),
                         {"coverage": "not_supplied", "components": "unknown",
                          "netRules": {"coverage": "not_supplied", "changed": "unknown", "lost": "unknown"},
                          "issues": []})
