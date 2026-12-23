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


def part(pid, ref, nets, x=0, footprint="fp", nc=None):
    pins = [dict(number=str(i + 1), name="P%d" % (i + 1), x=x + 10, y=10 * i, net=net,
                 nc=(nc or {}).get(str(i + 1), False)) for i, net in enumerate(nets)]
    return dict(id=pid, ref=ref, x=x, y=0, bounds=[x - 5, -5, x + 5, 5], pins=pins, footprint=footprint,
                footprintLibrary="lib")


def design(*pages, erc=None):
    rows = []
    for i, parts in enumerate(pages):
        rows.append(dict(id="page%d" % i, name="Sheet%d" % i, schematic="sch", schematicName="Main", board="A",
                         components=parts, wires=[], ports=[], flags=[], graphics=[], obstacles=[],
                         coverage="complete",
                         annotationCoverage={"Text": "complete", "Attribute": "complete", "nc": "complete"}))
    return dict(project="p", session="s", pages=rows, coverage="complete",
                erc=erc or dict(outcome="clean", findings=[]))


def nets(**groups):
    """Neutral two-page design: U1 and C1 on page 0, R1 and R2 on page 1."""
    return design([part("u1", "U1", groups["u"]), part("c1", "C1", groups["c"], x=50)],
                  [part("r1", "R1", groups["r1"]), part("r2", "R2", groups["r2"], x=50)])


class StableDiff(unittest.TestCase):
    def test_text_change_with_identical_bounds(self):
        before = design([part("u1", "U1", ["A"])])
        text = dict(id="t1", type="Text", bounds=[0, 0, 40, 10], text="Rev A\nΩ", x=0, y=0, rotation=0,
                    style=dict(color=None, font="Default", size=10, bold=False, italic=False, underline=False,
                               align=1))
        before["pages"][0]["graphics"].append(text)
        after = copy.deepcopy(before)
        after["pages"][0]["graphics"][0]["text"] = "Rev B\nΩ"
        report = projects.diff(before, after)
        self.assertEqual(report["outcome"], "changed")
        graphics = [c for c in report["changes"] if c["kind"] == "graphics"]
        self.assertEqual(graphics, [dict(page="page0", kind="graphics", added=[], removed=[], modified=[
            dict(id="t1", fields={"text": {"before": "Rev A\nΩ", "after": "Rev B\nΩ"}})])])
        self.assertEqual(report["coverage"]["text"], "complete")

    def test_text_partial_coverage_makes_diff_incomplete(self):
        before = design([part("u1", "U1", ["A"])])
        before["pages"][0]["graphics"].append(dict(id="t1", type="Text", bounds=[0, 0, 1, 1], text="x"))
        after = copy.deepcopy(before)
        after["pages"][0]["graphics"].append(dict(id="t2", type="Text", bounds=[5, 5, 6, 6], text=None))
        after["pages"][0]["annotationCoverage"]["Text"] = "partial"
        after["pages"][0]["graphics"][0]["text"] = "y"
        report = projects.diff(before, after)
        self.assertEqual(report["outcome"], "incomplete")
        self.assertEqual(report["coverage"]["text"], "partial")
        self.assertTrue(any(i.startswith("text content unavailable on page0") for i in report["issues"]))
        modified = next(c for c in report["changes"] if c["kind"] == "graphics")["modified"]
        self.assertEqual(modified[0]["fields"]["text"], {"before": "x", "after": "y"})
        # A legacy snapshot without captured Text content is never reported as unchanged.
        legacy = design([part("u1", "U1", ["A"])])
        del legacy["pages"][0]["annotationCoverage"]
        legacy["pages"][0]["graphics"].append(dict(id="t1", type="Text", bounds=[0, 0, 1, 1]))
        self.assertEqual(projects.diff(legacy, copy.deepcopy(legacy))["outcome"], "incomplete")

    def test_nc_unknown_makes_diff_incomplete(self):
        before = design([part("u1", "U1", ["A", ""], nc={"2": True})])
        after = copy.deepcopy(before)
        after["pages"][0]["components"][0]["pins"][1]["nc"] = "unknown"
        after["pages"][0]["annotationCoverage"]["nc"] = "partial"
        report = projects.diff(before, after)
        self.assertEqual(report["outcome"], "incomplete")
        self.assertEqual(report["coverage"]["nc"], "partial")
        self.assertEqual(report["pinChanges"], [dict(page="page0", ref="U1", number="2", before=["", True],
                                                     after=["", "unknown"], nc="unknown")])
        self.assertEqual(report["componentChanges"][0]["pins"],
                         [dict(number="2", fields={"nc": {"before": True, "after": "unknown"}}, nc="unknown")])
        # Verification never passes when an NC state is unknown.
        result = projects.verify(before, after, dict(kind="project"))
        self.assertEqual(result["outcome"], "incomplete")

    def test_merge_reports_both_prior_groups_even_if_label_survives(self):
        before = nets(u=["SIG", "$1N5"], c=["SIG", "GND"], r1=["$1N5", "GND"], r2=["SIG", "GND"])
        after = nets(u=["SIG", "SIG"], c=["SIG", "GND"], r1=["SIG", "GND"], r2=["SIG", "GND"])
        changes = projects.diff(before, after)["netChanges"]
        self.assertEqual(len(changes["merges"]), 1)
        merge = changes["merges"][0]
        self.assertEqual(merge["after"]["net"], "SIG")
        self.assertEqual(merge["labelSurvives"], "SIG")
        self.assertEqual([(g["net"], g["endpoints"]) for g in merge["before"]],
                         [("$1N5", ["R1.1", "U1.2"]), ("SIG", ["C1.1", "R2.1", "U1.1"])])
        self.assertEqual(merge["after"]["endpoints"], ["C1.1", "R1.1", "R2.1", "U1.1", "U1.2"])
        self.assertEqual((changes["splits"], changes["renumbered"], changes["moved"]), ([], [], []))

    def test_split_is_reverse_of_merge(self):
        merged = nets(u=["SIG", "SIG"], c=["SIG", "GND"], r1=["SIG", "GND"], r2=["SIG", "GND"])
        split = nets(u=["SIG", "$1N5"], c=["SIG", "GND"], r1=["$1N5", "GND"], r2=["SIG", "GND"])
        changes = projects.diff(merged, split)["netChanges"]
        self.assertEqual(changes["merges"], [])
        self.assertEqual(len(changes["splits"]), 1)
        self.assertEqual(changes["splits"][0]["before"]["net"], "SIG")
        self.assertEqual([g["endpoints"] for g in changes["splits"][0]["after"]],
                         [["R1.1", "U1.2"], ["C1.1", "R2.1", "U1.1"]])
        self.assertEqual(changes["splits"][0]["labelSurvives"], "SIG")

    def test_pure_auto_renumbering(self):
        before = nets(u=["$1N5", "GND"], c=["$1N5", "GND"], r1=["$2N9", "GND"], r2=["$2N9", "NAMED"])
        after = nets(u=["$1N7", "GND"], c=["$1N7", "GND"], r1=["$2N9", "GND"], r2=["$2N9", "OTHER"])
        changes = projects.diff(before, after)["netChanges"]
        self.assertEqual([(r["before"], r["after"], r["endpoints"]) for r in changes["renumbered"]],
                         [("$1N5", "$1N7", ["C1.1", "U1.1"])])
        self.assertEqual([(r["before"], r["after"], r["automatic"]) for r in changes["renamed"]],
                         [("NAMED", "OTHER", False)])
        self.assertEqual((changes["merges"], changes["splits"], changes["moved"]), ([], [], []))
        moved = nets(u=["A", "B"], c=["A", "B"], r1=["A", "B"], r2=["A", "B"])
        target = nets(u=["A", "B"], c=["B", "B"], r1=["A", "B"], r2=["A", "B"])
        changes = projects.diff(moved, target)["netChanges"]
        self.assertEqual([(m["endpoint"], m["before"], m["after"]) for m in changes["moved"]], [("C1.1", "A", "B")])
        self.assertEqual((changes["merges"], changes["splits"]), ([], []))

    def test_classification_independent_of_erc(self):
        before = nets(u=["SIG", "$1N5"], c=["SIG", "GND"], r1=["$1N5", "GND"], r2=["SIG", "GND"])
        after = nets(u=["SIG", "SIG"], c=["SIG", "GND"], r1=["SIG", "GND"], r2=["SIG", "GND"])
        plain = projects.diff(before, after)["netChanges"]
        for shot, finding in ((before, dict(type="warn", rule="NETLABEL", primitives=["u1"])),
                              (after, dict(type="error", rule="MULTINAME", primitives=["c1", "r1"]))):
            shot["erc"] = dict(outcome="violations", findings=[finding])
        report = projects.diff(before, after)
        self.assertEqual(report["netChanges"], plain)
        self.assertEqual(len(report["erc"]["added"]), 1)

    def test_stable_id_pin_only_change_reported_once(self):
        before = design([part("u1", "U1", ["A", "B"])])
        after = copy.deepcopy(before)
        after["pages"][0]["components"][0]["pins"][1]["name"] = "RENAMED"
        report = projects.diff(before, after)
        components = [c for c in report["changes"] if c["kind"] == "components"]
        self.assertEqual(len(components), 1)
        self.assertEqual((components[0]["added"], components[0]["removed"]), ([], []))
        self.assertEqual(components[0]["modified"], [dict(id="u1", fields={}, pins=[
            dict(number="2", fields={"name": {"before": "P2", "after": "RENAMED"}})])])
        self.assertEqual(len(report["componentChanges"]), 1)
        self.assertEqual(report["componentChanges"][0]["ref"], "U1")

    def test_footprint_only_change_reported_once(self):
        before = design([part("u1", "U1", ["A"]), part("c1", "C1", ["A"], x=50)])
        after = copy.deepcopy(before)
        after["pages"][0]["components"][0].update(footprint="fp2", footprintLibrary="project")
        report = projects.diff(before, after)
        self.assertEqual(report["outcome"], "changed")
        self.assertEqual(report["componentChanges"], [dict(page="page0", ref="U1", id="u1", fields={
            "footprint": {"before": "fp", "after": "fp2"},
            "footprintLibrary": {"before": "lib", "after": "project"}}, pins=[])])
        change = next(c for c in report["changes"] if c["kind"] == "components")
        self.assertEqual((change["added"], change["removed"], len(change["modified"])), ([], [], 1))
        self.assertEqual(report["pinChanges"], [])

    def test_cross_copy_semantic_diff_unchanged(self):
        before, original = snapshot("copy"), snapshot("original")
        self.assertEqual(projects.diff(before, original)["outcome"], "unchanged")
        original["pages"][0]["components"][0]["footprint"] = "other"
        report = projects.diff(before, original)
        self.assertEqual(report["outcome"], "changed")
        change = next(c for c in report["changes"] if c["kind"] == "components")
        # Across copies primitives are compared semantically, as before.
        self.assertEqual((len(change["added"]), len(change["removed"])), (1, 1))
        self.assertNotIn("modified", change)
        self.assertEqual(report["componentChanges"][0]["fields"], {"footprint": {"after": "other"}})
        self.assertEqual(report["componentChanges"][0]["id"], "original-part")
