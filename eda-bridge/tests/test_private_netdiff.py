"""Opt-in private benchmark. Set EDA_BRIDGE_PRIVATE_FIXTURES to a directory containing *.enet exports.

Optional EDA_BRIDGE_PRIVATE_EXPECT='{"file": "NAME.enet", "components": N, "nets": N, "netRules": N}' checks
counts of the named file (default: the last *.enet by name).
Files are read offline; nothing from them is written anywhere.
"""
import json
import os
from pathlib import Path
import unittest

import netdiff

ROOT = os.environ.get("EDA_BRIDGE_PRIVATE_FIXTURES")
FILES = sorted(Path(ROOT).glob("*.enet")) if ROOT and Path(ROOT).is_dir() else []
EXPECT = os.environ.get("EDA_BRIDGE_PRIVATE_EXPECT")


@unittest.skipUnless(FILES, "set EDA_BRIDGE_PRIVATE_FIXTURES to a directory with *.enet files")
class PrivateNetDiff(unittest.TestCase):
    def test_private_netlist_self_diff_is_unchanged(self):
        for path in FILES:
            data = path.read_text(encoding="utf-8-sig")
            result = netdiff.compare({}, {}, data, data)
            self.assertEqual(result["coverage"], "complete", (path.name, result["issues"]))
            self.assertEqual((result["components"], result["netRules"]["changed"], result["netRules"]["lost"]),
                             ([], [], []), path.name)
            self.assertIs(result["changed"], False)

    @unittest.skipUnless(EXPECT, "set EDA_BRIDGE_PRIVATE_EXPECT to check counts")
    def test_private_counts(self):
        expect = json.loads(EXPECT)
        name = expect.pop("file", None)
        path = next((f for f in FILES if f.name == name), None) if name else FILES[-1]
        self.assertIsNotNone(path, name)
        data = path.read_text(encoding="utf-8-sig")
        summary = netdiff.compare({}, {}, data, data)["summary"]["before"]
        for key, value in expect.items():
            self.assertEqual(summary[key], value, key)
