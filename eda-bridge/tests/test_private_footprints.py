"""Opt-in private benchmark: parse a real project-library footprint archive (*.elibz2) offline.

Set EDA_BRIDGE_PRIVATE_FIXTURES=<dir> (archives are found by footprints/*.elibz2). Optional
EDA_BRIDGE_PRIVATE_EXPECT='{"footprints": N, "pads": N, "sharedMaskOpenings": N}' checks counts.
Skipped when unset. Nothing from the archive is copied into the repository or printed.
"""
import glob
import json
import os
import unittest
import zipfile

import footprints as f

ROOT = os.environ.get("EDA_BRIDGE_PRIVATE_FIXTURES")
ARCHIVES = sorted(glob.glob(os.path.join(ROOT, "footprints", "*.elibz2"))) if ROOT else []


def _texts(path):
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if name.lower().endswith(".elibu"):
                yield archive.read(name).decode("utf-8")


def _known_or_unknown(value):
    if isinstance(value, dict):
        return bool(value) and all(_known_or_unknown(v) for v in value.values())
    return value == "unknown" or (isinstance(value, (int, float)) and not isinstance(value, bool))


@unittest.skipUnless(ARCHIVES, "set EDA_BRIDGE_PRIVATE_FIXTURES to a directory with footprints/*.elibz2")
class PrivateFootprints(unittest.TestCase):
    def test_private_archive_parses_with_explicit_coverage(self):
        counts = {"footprints": 0, "pads": 0, "sharedMaskOpenings": 0}
        for path in ARCHIVES:
            for text in _texts(path):
                uuids = [k for k, v in f.source_documents(text).items()
                         if isinstance(k, str) and v["records"]]
                self.assertTrue(uuids, "no footprint documents")
                for uuid in uuids:
                    parsed = f.parse_source(text, uuid)
                    self.assertEqual(parsed["state"], "complete")
                    self.assertTrue(parsed["pads"])
                    counts["footprints"] += 1
                    counts["pads"] += len(parsed["pads"])
                    for pad in parsed["pads"]:
                        for key in ("x", "y", "width", "height", "cornerRadius"):
                            self.assertTrue(_known_or_unknown(pad[key]), key)
                        self.assertTrue(_known_or_unknown(pad["mask"]["expansion"]))
                        self.assertTrue(_known_or_unknown(pad["paste"]["expansion"]))
                    for group in ("mask", "paste"):
                        for item in parsed[group]:
                            self.assertTrue(item["coversPads"] == "unknown" or isinstance(item["coversPads"], list))
                    counts["sharedMaskOpenings"] += sum(
                        1 for o in parsed["mask"] if isinstance(o["coversPads"], list) and len(o["coversPads"]) > 1)
                    for item in parsed["silk"] + parsed["other"]:
                        self.assertTrue(isinstance(item["bbox"], list) or item["bbox"] == "unknown")
                    self.assertEqual(parsed["model3d"]["state"], "unknown")
        expect = json.loads(os.environ.get("EDA_BRIDGE_PRIVATE_EXPECT") or "{}")
        for key in ("footprints", "pads", "sharedMaskOpenings"):
            if key in expect:
                self.assertEqual(counts[key], expect[key], key)


if __name__ == "__main__":
    unittest.main()
