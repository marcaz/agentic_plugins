import copy
from pathlib import Path
import tempfile
import unittest

import projects


def sheet(prefix):
    part = dict(id=prefix+"-part", ref="U1", x=0, y=0, bounds=[-5, -5, 5, 5],
                pins=[dict(number="1", name="TX", x=10, y=0, net="", nc=False),
                      dict(number="2", name="RX", x=10, y=20, net="LOCAL", nc=False)])
    return dict(id=prefix, name="Controller", schematic=prefix+"-sch", schematicName="Logic", board="A",
                components=[part], wires=[], ports=[], flags=[], graphics=[], obstacles=[], coverage="complete")


def snapshot(prefix):
    return dict(project=prefix+"-project", session=prefix+"-session", pages=[sheet(prefix)], coverage="complete",
                unsaved=False, erc=dict(outcome="clean", findings=[]))


def request():
    return dict(newPages=[dict(id="@new", name="Interface", schematic="copy-sch")],
                parts=[dict(ref="U2", page="@new", uuid="dev", libraryUuid="lib", x=100, y=0,
                            bounds=[-5, -5, 5, 5], pins=[dict(number="8", name="TXD", x=-10, y=0)])],
                ports=[dict(page="copy", x=10, y=0, net="TX", direction="OUT"),
                       dict(page="@new", x=90, y=0, net="TX", direction="IN")])


def edited(prefix):
    shot = snapshot(prefix)
    page = shot["pages"][0]
    page["components"][0]["pins"][0]["net"] = "TX"
    page["ports"].append(dict(id=prefix+"-out", net="TX", x=10, y=0, direction="OUT", rotation=0, mirror=False))
    second = sheet(prefix)
    second.update(id=prefix+"-generated", name="Interface", components=[
        dict(ref="U2", id=prefix+"-device", libraryUuid="lib", uuid="dev", x=100, y=0,
             rotation=0, mirror=False, bounds=[95, -5, 105, 5],
             pins=[dict(number="8", name="TXD", x=90, y=0, net="TX", nc=False)])],
        ports=[dict(id=prefix+"-in", net="TX", x=90, y=0, direction="IN")])
    shot["pages"].append(second)
    return shot


class Projects(unittest.TestCase):
    def setUp(self):
        self.before = snapshot("copy")
        self.after = edited("copy")
        self.plan = projects.plan(self.before, request())
        self.original = snapshot("original")
        self.original["recovery"] = dict(file="backup.zip", sha256="d"*64)

    def transfer(self, current=None):
        return projects.transfer(self.original, self.before, self.after, current or self.original, self.plan)

    def test_two_sheets_and_id_mapping(self):
        self.assertEqual(self.plan["navigation"], ["@new", "copy", "@new"])
        self.assertEqual(self.plan["dependencies"], [[], [0], [1], [2]])
        self.assertEqual(self.plan["groups"][0]["pages"], ["@new", "copy"])
        self.assertEqual(self.before, snapshot("copy"))
        result = projects.verify(self.before, self.after, self.plan)
        self.assertEqual(result["outcome"], "verified", result)
        self.assertEqual(len(result["diff"]["pinChanges"]), 2)
        dest = self.transfer()
        self.assertEqual(dest["steps"][0]["schematic"], "original-sch")
        self.assertEqual(dest["steps"][2]["page"], "original")
        self.assertEqual(dest["evidence"]["mapping"]["objects"]["copy"]["copy-part"], "original-part")
        actual = edited("original")
        result = projects.verify(self.original, actual, dest)
        self.assertEqual(result["outcome"], "verified", result)
        actual["pages"][1]["components"][0]["footprint"] = "unexpected"
        self.assertEqual(projects.verify(self.original, actual, dest)["outcome"], "failed")

    def test_preview_regeneration_and_tampering(self):
        svg = projects.preview(self.before, self.plan)
        self.assertIn("Create sheet Interface", svg)
        self.assertIn("Place U2", svg)
        self.assertIn("OUT", svg)
        dest = self.transfer()
        dest["evidence"]["recovery"]["sha256"] = "e"*64
        self.assertEqual(projects.verify(self.original, edited("original"), dest)["outcome"], "failed")
        self.plan["steps"].reverse()
        with self.assertRaises(ValueError):
            projects.preview(self.before, self.plan)

    def test_wire_and_marker(self):
        spec = {"connections": [{"from": "U1.1", "to": "U1.2", "net": "LOCAL", "page": "copy"}],
                "flags": [dict(page="copy", x=10, y=10, net="LOCAL", flag="Ground")]}
        reviewed = projects.plan(self.before, spec)
        after = snapshot("copy")
        page = after["pages"][0]
        page["components"][0]["pins"][0]["net"] = "LOCAL"
        page["wires"].append(dict(id="w", line=[[10, 0, 10, 20]], net="LOCAL"))
        page["flags"].append(dict(id="g", flag="Ground", x=10, y=10, net="LOCAL"))
        self.assertEqual(projects.verify(self.before, after, reviewed)["outcome"], "verified")
        page["wires"][0]["line"][0][-1] += 10
        self.assertEqual(projects.verify(self.before, after, reviewed)["outcome"], "failed")

    def test_unknown_existing_marker(self):
        for shot in (self.before, self.after):
            shot["pages"][0]["ports"].append(dict(id="existing", net="RX", x=55, y=55, direction="unknown"))
        reviewed = projects.plan(self.before, request())
        self.assertEqual(projects.verify(self.before, self.after, reviewed)["outcome"], "verified")
        self.before["pages"][0]["ports"][0]["net"] = "TX"
        with self.assertRaisesRegex(ValueError, "unresolved existing marker"):
            projects.plan(self.before, request())

    def test_recovery_match_checks_ids_and_properties(self):
        self.assertEqual(projects.diff(self.before, self.original)["outcome"], "unchanged")
        self.original["pages"][0]["components"][0]["pins"][0]["name"] = "other"
        self.assertEqual(projects.diff(self.before, self.original)["outcome"], "changed")
        with self.assertRaisesRegex(ValueError, "semantic mismatch"):
            self.transfer()

    def test_flags_and_local_names(self):
        other = sheet("copy")
        other.update(id="other", name="Other")
        other["components"][0]["ref"] = "U3"
        self.before["pages"].append(other)
        spec = dict(flags=[dict(page="copy", x=10, y=0, net="VDD", flag="Power")])
        p = projects.plan(self.before, spec)
        after = copy.deepcopy(self.before)
        after["pages"][0]["flags"].append(dict(id="flag", x=10, y=0, net="VDD", flag="Power"))
        after["pages"][0]["components"][0]["pins"][0]["net"] = "VDD"
        self.assertEqual(projects.verify(self.before, after, p)["outcome"], "verified")
        after["pages"][1]["components"][0]["pins"][1]["net"] = "VDD"
        self.assertEqual(projects.verify(self.before, after, p)["outcome"], "failed")

    def test_incomplete_coverage_or_unknown_marker(self):
        for key in ("coverage", "erc", "marker"):
            after = edited("copy")
            if key == "coverage":
                after["pages"][1]["coverage"] = "partial"
            elif key == "erc":
                after["erc"]["outcome"] = "incomplete"
            else:
                after["pages"][1]["ports"][0]["direction"] = "unknown"
            self.assertEqual(projects.verify(self.before, after, self.plan)["outcome"], "incomplete")

    def test_per_page_geometry_and_membership(self):
        for key in ("extra", "name", "pin", "swap", "session", "missing"):
            after = edited("copy")
            page = after["pages"][0]
            if key == "extra":
                page["obstacles"].append([20, 30, 40, 50])
            elif key == "name":
                page["name"] = "Unexpected"
            elif key == "pin":
                page["components"][0]["pins"][1]["net"] = "TX"
            elif key == "swap":
                page["ports"][0]["direction"] = "IN"
            elif key == "missing":
                after["pages"].pop()
            else:
                after["session"] = "new"
            self.assertEqual(projects.verify(self.before, after, self.plan)["outcome"], "failed", key)

    def test_wrong_port_and_floating_marker(self):
        for edit in (dict(direction="OUT"), dict(x=91), dict(net="tx"), dict(direction="unknown")):
            spec = request()
            spec["ports"][1].update(edit)
            with self.assertRaises(ValueError):
                projects.plan(self.before, spec)

    def test_stale_copy_and_unsafe_destination(self):
        for edit in (dict(session="changed"), dict(unsaved=True), dict(coverage="partial")):
            with self.assertRaises(ValueError):
                self.transfer(dict(self.original, **edit))
        stale = copy.deepcopy(self.original)
        stale["pages"][0]["components"][0]["x"] += 1
        with self.assertRaises(ValueError):
            self.transfer(stale)
        del self.original["recovery"]
        with self.assertRaises(ValueError):
            self.transfer()

    def test_ambiguous_match(self):
        for snapshot_ in (self.before, self.original):
            snapshot_["pages"][0]["graphics"] = [
                dict(id=i, type="Text", text="same", bounds=[0, 0, 1, 1]) for i in ("1", "2")]
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            projects.match(self.before, self.original)

    def test_floating_pins_are_independent_but_relational_findings_stay_grouped(self):
        before = copy.deepcopy(self.before)
        after = copy.deepcopy(self.before)
        for rule, count in (("CHECKFLOATPIN", 0), ("OUT-OUT", 1)):
            for shot, ids in ((before, ["a", "b"]), (after, ["b"])):
                shot["erc"] = dict(outcome="violations", findings=[
                    dict(type="warn", rule=rule, primitives=ids)])
            report = projects.diff(before, after)
            self.assertEqual(len(report["erc"]["added"]), count)
            self.assertEqual(len(report["erc"]["removed"]), 1)

    def test_existing_error_and_added_warning(self):
        for shot in (self.before, self.original, self.after):
            page = shot["pages"][0]
            ref = dict(primitiveId=page["components"][0]["id"], sheet=page["id"])
            shot["erc"] = dict(outcome="violations", findings=[dict(type="error", rule="old", primitives=[ref])])
        self.plan = projects.plan(self.before, request())
        self.transfer()
        warning = dict(type="warn", rule="new", primitives=[])
        self.after["erc"]["findings"].append(warning)
        with self.assertRaises(ValueError):
            self.transfer()
        self.plan = projects.plan(self.before, dict(request(), reviewWarnings=[warning]))
        self.transfer()

    def test_erc_pin_ids_in_separate_copies(self):
        for shot in (self.before, self.original):
            page = shot["pages"][0]
            ref = dict(primitiveId=page["components"][0]["id"]+"-e7", sheet=page["id"],
                       designator="U1", name="2")
            shot["erc"] = dict(outcome="violations", findings=[dict(type="warn", rule="float", primitives=[ref])])
        projects.match(self.before, self.original)
        ref["name"] = "9"
        with self.assertRaises(ValueError):
            projects.match(self.before, self.original)

    def test_interruption_requires_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "operations.jsonl"
            projects.start_journal(path, self.plan)
            with self.assertRaises(FileExistsError):
                projects.start_journal(path, self.plan)
            projects.record(path, 0, "started")
            projects.record(path, 0, "completed", {"id": "generated"})
            projects.record(path, 1, "started")
            result = projects.inspect_journal(path)
            self.assertEqual(result["completed"], [0])
            self.assertEqual(result["uncertain"], [1])
            self.assertEqual(result["unattempted"], [2, 3])
            self.assertTrue(result["requiresReadback"])
            projects.record(path, 1, "uncertain")
            with self.assertRaises(ValueError):
                projects.record(path, 2, "started")
            path.write_bytes(path.read_bytes()[:-3])
            damaged = projects.inspect_journal(path)
            self.assertTrue(damaged["requiresReadback"])
            self.assertTrue(damaged["issues"])
