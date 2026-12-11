"""Tests for stale_nets.py using a slice of the 2026-12-02 21:31 project backup.

Run from the plugin root:  python -m unittest discover -s tests
"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import stale_nets  # noqa: E402

with open(os.path.join(HERE, "fixtures", "stale_case.json"), encoding="utf-8") as f:
    CASE = json.load(f)


def by_net(rep):
    return {s["net"]: s for s in rep["stale"]}


class StaleNets(unittest.TestCase):
    def setUp(self):
        self.rep = stale_nets.find_stale(CASE["model"], CASE["sch_pins"])
        self.nets = by_net(self.rep)

    def test_gpio20_is_one_fixable_island_to_spi0_miso(self):
        s = self.nets["GPIO20"]
        self.assertEqual(s["reason"], "not in schematic")
        self.assertEqual(len(s["islands"]), 1)
        isl = s["islands"][0]
        self.assertEqual(isl["status"], "fixable")
        self.assertEqual(isl["target"], "SPI0_MISO")
        self.assertEqual(sorted(isl["touches"]["SPI0_MISO"]), ["U3.20", "U9.8"])
        self.assertEqual(len(isl["lines"]), 6)
        self.assertEqual(isl["vias"], ["ee8e3dabc1c2f799"])
        self.assertEqual(len(isl["teardrops"]), 3)

    def test_copper_joining_two_schematic_nets_is_a_short(self):
        isl = self.nets["GPIO30"]["islands"][0]
        self.assertEqual(isl["status"], "short")
        self.assertIsNone(isl["target"])
        self.assertEqual(set(isl["touches"]), {"UART0_TX", "PIOUART4_TX"})

    def test_copper_touching_no_pad_is_floating(self):
        statuses = sorted(i["status"] for i in self.nets["GPIO6"]["islands"])
        self.assertEqual(statuses, ["fixable", "floating"])

    def test_auto_named_net_is_retargeted(self):
        isl = self.nets["$1N217"]["islands"][0]
        self.assertEqual((isl["status"], isl["target"]), ("fixable", "$1N394"))

    def test_no_pad_mismatches_in_fixture(self):
        self.assertEqual(self.rep["pad_mismatches"], [])

    def test_valid_net_is_not_reported(self):
        model = {"lines": [{"id": "a", "net": "N1", "layer": 1, "x1": 0, "y1": 0, "x2": 100, "y2": 0, "width": 8}],
                 "vias": [], "teardrops": [], "pours": [], "arcs": [],
                 "pads": [{"des": "R1", "num": "1", "net": "N1", "x": 0, "y": 0, "w": 20, "h": 20, "layer": 1}]}
        rep = stale_nets.find_stale(model, {"R1": {"1": {"net": "N1"}}})
        self.assertEqual(rep["stale"], [])
        self.assertIn("CLEAN", stale_nets.format_report(rep))

    def test_net_renamed_after_export_is_not_stale(self):
        model = {"lines": [{"id": "a", "net": "VREG_LX", "layer": 1, "x1": 0, "y1": 0, "x2": 100, "y2": 0, "width": 8}],
                 "vias": [], "teardrops": [], "pours": [], "arcs": [],
                 "pads": [{"des": "U3", "num": "63", "net": "VREG_LX", "x": 0, "y": 0, "w": 20, "h": 20, "layer": 1},
                          {"des": "L4", "num": "1", "net": "VREG_LX", "x": 100, "y": 0, "w": 20, "h": 20, "layer": 1}]}
        sch = {"U3": {"63": {"net": "$1N394"}}, "L4": {"1": {"net": "$1N394"}}}
        rep = stale_nets.find_stale(model, sch)
        self.assertEqual(rep["stale"], [])
        self.assertEqual(rep["pad_mismatches"], [])
        self.assertEqual(rep["newer_than_netlist"], ["VREG_LX"])

    def test_rotated_pad_hit(self):
        pad = {"x": 0, "y": 0, "w": 40, "h": 10, "angle": 90, "layer": 1}
        self.assertTrue(stale_nets._in_pad(0, 18, pad, 0))
        self.assertFalse(stale_nets._in_pad(18, 0, pad, 0))


if __name__ == "__main__":
    unittest.main()
