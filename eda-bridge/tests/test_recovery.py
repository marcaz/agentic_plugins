"""Recovery ZIP freshness with synthetic backups. Offline only."""
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import recovery

PAGES = {"p1": [("COMPONENT", "c1"), ("WIRE", "w1")], "p2": [("COMPONENT", "c2"), ("WIRE", "w2")]}


def backup(folder, pages, name="backup.zip", extra=()):
    lines = []
    for uuid, records in pages.items():
        lines.append('{"type":"DOCHEAD"}||{"docType":"SCH_PAGE","uuid":"%s"}|' % uuid)
        lines += ['{"type":"%s","id":"%s"}||{"v":1}|' % record for record in records]
    lines += list(extra)
    path = Path(folder) / name
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("project.epru", "\n".join(lines))
    return str(path)


def page(uuid, components, wires, coverage="complete"):
    return dict(id=uuid, coverage=coverage, components=[dict(id=c) for c in components],
                wires=[dict(id=w) for w in wires], ports=[], flags=[], graphics=[])


def snapshot(p2_wire="w2"):
    return dict(project="proj", pages=[page("p1", ["c1"], ["w1"]), page("p2", ["c2"], [p2_wire])])


class Recovery(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_affected_page_match_vs_other_page_differences(self):
        path = backup(self.temp.name, PAGES)
        with patch.object(recovery, "CONFIRMED", frozenset(recovery.RECORD_MAP)):
            result = recovery.check(path, "p1", snapshot(p2_wire="w9"))
        self.assertEqual(result["affectedPage"], "match")
        self.assertEqual(result["otherPages"], [{"page": "p2", "status": "differs"}])
        self.assertEqual(result["scope"], "local-geometry-match")
        self.assertRegex(result["sha256"], "^[0-9a-f]{64}$")
        with patch.object(recovery, "CONFIRMED", frozenset(recovery.RECORD_MAP)):
            changed = recovery.check(path, "p2", snapshot(p2_wire="w9"))
        self.assertEqual(changed["affectedPage"], "differs")
        self.assertEqual(changed["scope"], "unknown")
        with self.assertRaisesRegex(ValueError, "must contain the reviewed schematic page"):
            recovery.check(path, "p3", snapshot())

    def test_local_match_is_not_whole_project_restore(self):
        path = backup(self.temp.name, PAGES)
        current = snapshot()
        with patch.object(recovery, "CONFIRMED", frozenset(recovery.RECORD_MAP)):
            local = recovery.check(path, "p1", current)
            self.assertEqual(local["affectedPage"], "match")
            self.assertEqual(local["wholeProject"], "unverified")
            evidence = {"file": local["file"], "sha256": local["sha256"]}
            certified = dict(current, recovery=evidence, unsaved=False)
            self.assertEqual(recovery.check(path, "p1", current, certified)["wholeProject"], "verified-restore")
            stale = dict(snapshot(p2_wire="w9"), recovery=evidence, unsaved=False)
            self.assertEqual(recovery.check(path, "p1", current, stale)["wholeProject"], "unverified")
            other = dict(current, recovery=dict(evidence, sha256="0" * 64), unsaved=False)
            self.assertEqual(recovery.check(path, "p1", current, other)["wholeProject"], "unverified")
            self.assertEqual(recovery.check(path, "p1", None, certified)["wholeProject"], "unverified")

    def test_unknown_records_report_unknown(self):
        path = backup(self.temp.name, PAGES)
        # Default: the record mapping is unconfirmed, so even identical IDs are not a match.
        result = recovery.check(path, "p1", snapshot())
        self.assertEqual(result["affectedPage"], "unknown")
        self.assertEqual(result["scope"], "unknown")
        self.assertTrue(any("unconfirmed" in r for r in result["reasons"]))
        self.assertEqual(recovery.check(path, "p1")["affectedPage"], "unknown")
        self.assertEqual(recovery.check(path, "p1")["otherPages"], [{"page": "p2", "status": "unknown"}])
        texts = backup(self.temp.name, {"p1": PAGES["p1"] + [("TEXT", "t1")], "p2": PAGES["p2"]}, "text.zip")
        partial = dict(snapshot(), pages=[page("p1", ["c1"], ["w1"], coverage="partial"), page("p2", ["c2"], ["w2"])])
        with patch.object(recovery, "CONFIRMED", frozenset(recovery.RECORD_MAP)):
            self.assertEqual(recovery.check(texts, "p1", snapshot())["affectedPage"], "unknown")
            self.assertEqual(recovery.check(path, "p1", partial)["affectedPage"], "unknown")
            missing = recovery.check(path, "p1", dict(snapshot(), pages=[page("p1", ["c1"], ["w1"])]))
            self.assertEqual(missing["otherPages"], [{"page": "p2", "status": "missing-in-snapshot"}])
