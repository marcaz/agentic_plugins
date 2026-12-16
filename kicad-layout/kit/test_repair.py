"""Use KiCad 10's Python. The integration test needs the installed mixer demo."""
from pathlib import Path
import tempfile
import unittest

import repair


class RepairTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = repair.DEMO.read_bytes()
        cls.items = repair.geometry(repair.DEMO)
        cls.plans = list(repair.proposals(cls.items, cls.raw, "Net-(IC2A-OUT)"))

    def test_scoped_patch(self):
        plan = self.plans[0]
        for invalid in [dict(plan,sha256="stale"),dict(plan,net="GND"),
                        dict(plan,protected_nets=[plan["net"]])]:
            with self.assertRaises(ValueError):
                repair.patch(self.raw,self.items,invalid)
        uid = next(iter(plan["edits"]))
        locked = dict(self.items)
        locked[uid] = dict(locked[uid],locked=True)
        with self.assertRaises(ValueError):
            repair.patch(self.raw,locked,plan)

    def test_equal_counts_are_not_equivalent(self):
        data = {k:[] for k in repair.SECTIONS}
        issue = dict(type="clearance", description="gap", severity="error", items=[dict(uuid="a")])
        before = repair.findings(dict(data, violations=[issue]))
        after = repair.findings(dict(data, violations=[dict(issue,items=[dict(uuid="b")])]))
        self.assertTrue(after-before)

    def test_choose_real_mixer(self):
        with tempfile.TemporaryDirectory() as d:
            path = repair.copy_project(repair.DEMO,Path(d)/"input")
            rules = path.with_suffix(".kicad_pro").read_bytes()
            baseline, _ = repair.check(path)
            bad = dict(self.plans[0],edits={"eca8cec0-67fd-4798-bda1-5905be28677f":[]})
            result = repair.choose(path,[*self.plans,bad],baseline,self.items)
            self.assertFalse(result["trials"][-1]["accepted"])
            self.assertGreater(result["trials"][-1]["new_count"],0)
            self.assertTrue(result["accepted"],result["trials"])
            self.assertEqual(len(repair.geometry(path)),len(self.items)-1)
            self.assertEqual(path.with_suffix(".kicad_pro").read_bytes(),rules)
            self.assertEqual(repair.DEMO.read_bytes(),self.raw)


if __name__ == "__main__":
    unittest.main()
