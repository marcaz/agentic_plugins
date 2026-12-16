"""Verify the synthetic blocked routes against real KiCad reports."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from benchmarks import blocked
from benchmarks.blocked_fixtures import FIXTURES, build
from core import fingerprint


class BlockedBenchmarkTests(unittest.TestCase):
    def test_fixture_files_are_reproducible(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            for fixture in FIXTURES:
                with self.subTest(fixture=fixture.name):
                    first = build(fixture, root / (fixture.name + "-a"))
                    second = build(fixture, root / (fixture.name + "-b"))
                    self.assertEqual(fingerprint(first), fingerprint(second))

    def test_dense_repairs_each_obstruction_with_real_drc(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            for fixture in FIXTURES:
                with self.subTest(fixture=fixture.name):
                    baseline = blocked._prepare(fixture, root / fixture.name)
                    result = blocked._trial(fixture, baseline, root / (fixture.name + "-dense"), "dense")
                    self.assertEqual(result["status"], "accepted", result)
                    self.assertEqual(result["after"]["opens"], 0)
                    self.assertEqual(result["after"]["vias"] - baseline[3]["vias"], fixture.vias)
                    self.assertTrue(all(value >= 0 for value in result["seconds"].values()))
                    json.dumps(result, allow_nan=False)

    def test_five_alternating_matched_runs_and_paired_median(self):
        def trial(fixture, baseline, folder, strategy, drc_cache):
            seconds = dict.fromkeys(blocked._PHASES, 0.01)
            seconds["total"] = 0.3 if strategy == "dense" else 0.5
            return {"status": "accepted", "source_hash": baseline[1], "seconds": seconds}

        with (patch.object(blocked, "FIXTURES", FIXTURES[:2]),
              patch.object(blocked, "_prepare", return_value=(None, "source", {}, {}, {})),
              patch.object(blocked, "_trial", side_effect=trial) as trials):
            result = blocked.run()

        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["repeats"], 5)
        self.assertEqual(result["performance"]["reduction_percent"], 40)
        self.assertTrue(result["performance"]["target_met"])
        result["fixtures"][0]["pairs"][0]["classic"]["drc_reused"] = True
        self.assertIsNone(blocked._performance(result["fixtures"]))
        self.assertEqual(trials.call_count, 20)
        self.assertEqual(len({call.args[2] for call in trials.call_args_list}), 20)
        for index, fixture in enumerate(result["fixtures"]):
            self.assertEqual(len(fixture["pairs"]), 5)
            self.assertEqual(fixture["comparison"]["both_accepted"], 5)
            self.assertEqual(fixture["comparison"]["median_dense_minus_classic_seconds"], -0.2)
            for repeat, pair in enumerate(fixture["pairs"]):
                expected_first = "dense" if (index + repeat) % 2 else "classic"
                self.assertEqual(pair["order"][0], expected_first)
                self.assertEqual(pair["classic"]["source_hash"], pair["dense"]["source_hash"])
        json.dumps(result, allow_nan=False)

    def test_unmatched_and_nondeterministic_results(self):
        phases = dict.fromkeys(blocked._PHASES)
        miss = {"status": "no_proposal", "seconds": dict(phases, total=0.1, proposal=0.1)}
        hit = {"status": "accepted", "geometry_hash": "first", "seconds": dict(phases, total=0.5)}
        pairs = [{"classic": miss, "dense": hit},
                 {"classic": miss, "dense": dict(hit, geometry_hash="second")}]
        result = blocked._summarize(pairs)
        self.assertEqual(result["both_accepted"], 0)
        self.assertIsNone(result["median_dense_minus_classic_seconds"])
        self.assertIsNone(result["strategies"]["classic"]["median_seconds"]["drc"])
        self.assertTrue(result["strategies"]["classic"]["deterministic"])
        self.assertFalse(result["strategies"]["dense"]["deterministic"])


if __name__ == "__main__":
    unittest.main()
