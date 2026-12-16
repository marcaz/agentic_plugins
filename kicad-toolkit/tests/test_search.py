"""Focused optimizer tests. All boards are synthetic, all external DRCs mocked."""
from itertools import islice
import json
from pathlib import Path
import tempfile
from threading import Barrier, Event
import unittest
from unittest.mock import patch

import pcbnew as k

import core
import optimization as opt
from optimization.settings import settings


class SearchTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = root / "input" / "search.kicad_pcb"
        self.source.parent.mkdir()
        self.output = root / "out"
        board = k.BOARD()
        board.Add(k.NETINFO_ITEM(board, "A"))
        core.apply(board, dict(net="A", add=[dict(layer=0, width=200_000,
                   points=[[x * 1_000_000, 0] for x in range(4)])]), {})
        self.assertTrue(k.SaveBoard(str(self.source), board, True))
        self.source.with_suffix(".kicad_pro").write_text("{}")
        self.source.with_suffix(".kicad_sch").write_text("test")
        self.original = core.fingerprint(self.source)
        self.report = dict(violations=[], unconnected_items=[], schematic_parity=[])
        self.enterContext(patch("validation._verify_binding"))
        self.check = self.enterContext(patch("validation.check", return_value=self.report))

    def tearDown(self):
        self.assertEqual(self.original, core.fingerprint(self.source))

    def test_width_one_reuses_checks_and_never_issues_live_plan(self):
        result = opt.optimize(self.source, dict(max_rounds=4, objective="tracks"), self.output)
        self.assertEqual([s["status"] for s in result["rounds"]], ["accepted", "accepted", "rejected"])
        self.assertEqual(result["after"]["tracks"], 1)
        self.assertIsNone(result["plan"])
        self.assertEqual(self.check.call_count, 3)
        self.assertEqual(result["profile"]["cache_hits"], 2)
        self.assertEqual(core.geometry_hash(core.load(result["candidate"])), result["geometry_hash"])
        self.assertTrue(all("review_hash" not in (s["plan"] or {}) for s in result["rounds"]))
        json.dumps(result, allow_nan=False)

    def test_beam_recovers_from_first_dead_end(self):
        def branch(board, report, limits):
            tracks = list(board.GetTracks())
            if len(tracks) == 2 and any(tuple(t.GetStart()) == (2_000_000, 0)
                                        or tuple(t.GetEnd()) == (2_000_000, 0) for t in tracks):
                return
            yield from opt.cleanup(board, report, limits)

        with patch.object(opt, "proposals", branch):
            greedy = opt.optimize(self.source, dict(max_rounds=2))
            beam = opt.optimize(self.source, dict(max_rounds=2, beam_width=2), self.output)
        self.assertEqual(greedy["after"]["tracks"], 2)
        self.assertEqual(beam["after"]["tracks"], 1)
        self.assertEqual(beam["rounds"][0]["selected"], 1)
        self.assertEqual(beam["rounds"][1]["before"], beam["rounds"][0]["after"])
        self.assertEqual(beam["profile"]["validated"], 3)
        self.assertEqual(core.geometry_hash(core.load(beam["candidate"])), beam["geometry_hash"])

    def test_parallel_isolation_and_stable_tie(self):
        rendezvous, second = Barrier(2, timeout=5), Event()
        paths = []

        def check(path):
            if path.parent.name != "base":
                paths.append(path)
                rendezvous.wait()
                if path.parent.name == "1":
                    self.assertTrue(second.wait(5))
                else:
                    second.set()
            return self.report

        self.check.side_effect = check
        limits = dict(workers=2, max_candidates=2)
        result = opt.optimize(self.source, limits)
        self.assertEqual(len(set(paths)), 2)
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertEqual(result["selected"], 0)
        self.assertEqual(result["profile"]["drc_runs"], 3)
        self.assertEqual(result["plan"]["review_hash"], opt.review_hash(result["plan"], limits))
        self.assertIs(opt.settings, settings)
        self.check.side_effect = None
        serial = opt.optimize(self.source, dict(workers=1, max_candidates=2))
        self.assertEqual(serial["geometry_hash"], result["geometry_hash"])
        self.assertEqual(serial["trials"], result["trials"])

    def test_round_cap_is_shared_by_the_beam(self):
        allocated = []

        def branch(board, report, limits):
            allocated.append(limits["max_candidates"])
            plans = list(opt.cleanup(board, report, limits))
            yield from plans + plans

        with patch.object(opt, "proposals", branch):
            result = opt.optimize(self.source, dict(max_candidates=2, beam_width=2, max_rounds=2))
        self.assertEqual(allocated, [2, 1, 1])
        self.assertEqual(result["profile"]["generated"], 4)
        self.assertEqual(result["after"]["tracks"], 1)

    def test_cache_uses_content_but_revalidates_each_scope(self):
        plan = dict(net="A", objective="tracks")
        with patch("optimization.evaluation.stage", return_value="unchanged"):
            result = opt.optimize(self.source, dict(workers=2),
                                  plans=[plan, plan, dict(plan, objective="length")])
        self.assertEqual(self.check.call_count, 1)
        self.assertEqual(result["profile"]["duplicates"], 1)
        self.assertEqual(result["profile"]["cache_hits"], 2)
        self.assertEqual(result["profile"]["validated"], 2)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("length", result["trials"][1]["reasons"][0])

    def test_exact_branch_budgets(self):
        seen = []

        def generate(board, report, limits):
            seen.append(limits)
            start, end = (3_000_000, 4_000_001) if len(seen) == 1 else (4_000_001, 5_000_001)
            yield dict(net="A", objective="opens",
                       add=[dict(layer=0, width=200_000, points=[[start, 0], [end, 0]])],
                       vias=[dict(at=[end, 0], diameter=600_000, drill=300_000)])

        opening = dict(type="test", severity="error", description="gap", items=[])
        self.check.side_effect = [dict(self.report, unconnected_items=[opening] * n) for n in (2, 1, 0)]
        caps = dict(max_added_length_mm=2, max_added_vias=1)
        limits = dict(max_rounds=2, per_net={"A": caps, "a": dict(caps)},
                      max_added_length_mm=3, max_added_vias=2)
        with patch.object(opt, "proposals", generate):
            result = opt.optimize(self.source, limits)
        self.assertEqual(result["status"], "accepted", result)
        self.assertEqual(result["after"]["opens"], 1)
        last = result["rounds"][-1]
        self.assertEqual(last["status"], "rejected")
        self.assertIn("Exceeded per-net length budget for A", last["trials"][0]["reasons"])
        self.assertIn("Exceeded per-net via budget for A", last["trials"][0]["reasons"])
        self.assertEqual(seen[1]["per_net"]["A"], dict(max_added_length_mm=0.999999, max_added_vias=0))
        self.assertEqual(seen[1]["per_net"]["a"], caps)
        self.assertEqual(seen[1]["max_added_length_mm"], 1.999999)
        self.assertEqual(seen[1]["max_added_vias"], 1)
        self.assertEqual(limits["per_net"]["A"]["max_added_vias"], 1)

    def test_v2_reroute_can_win_over_first_passing_merge(self):
        board = core.load(self.source)
        ids = sorted(t.m_Uuid.AsString() for t in board.GetTracks())
        edits = {uid: [] for uid in ids}
        edits[ids[0]] = [[0, 0], [3_000_000, 0]]
        plan = dict(version=2, net="A", objective="tracks", changes=[dict(net="A", edits=edits)])
        limits = dict(strategy="reroute", max_rounds=2, objective="tracks", max_candidates=2)
        with patch("rerouting.propose", side_effect=[[plan], []]):
            result = opt.optimize(self.source, limits)
        self.assertEqual(result["rounds"][0]["selected"], 1)
        self.assertEqual(result["rounds"][0]["plan"]["version"], 2)
        self.assertEqual(result["after"]["tracks"], 1)
        self.assertIsNone(result["plan"])

    def test_reroute_gets_slot_and_fallback(self):
        report = dict(unconnected_items=[{}])
        with patch("routing.propose", return_value=["a", "b", "c"]), \
                patch("rerouting.propose", return_value=["r"]) as repair:
            def plans(cap):
                return list(islice(opt.proposals(None, report, dict(strategy="reroute",
                                   max_candidates=cap)), cap))
            self.assertEqual(plans(2), ["a", "r"])
            self.assertEqual(plans(1), ["r"])
            with patch.object(opt, "cleanup", return_value=["c", "d"]):
                result = opt.proposals(None, self.report, dict(strategy="reroute",
                                       objective="length", max_candidates=2))
                self.assertEqual(list(result), ["c", "r"])
            repair.return_value = []
            self.assertEqual(plans(2), ["a", "b"])

    def test_explicit_plan_stays_single_round(self):
        plan = next(opt.proposals(core.load(self.source), self.report, {}))
        limits = dict(max_rounds=4, beam_width=2)
        result = opt.optimize(self.source, limits, plans=[dict(plan, source_hash="stale"), plan])
        self.assertEqual(result["profile"]["rounds"], 1)
        self.assertEqual(result["trials"][0]["reasons"], ["Stale project"])
        self.assertEqual(result["selected"], 1)
        self.assertEqual(result["plan"]["review_hash"], opt.review_hash(result["plan"], limits))

    def test_deadline_finishes_started_check_and_preserves_review_limits(self):
        now = [0.]
        limits = dict(max_seconds=5)

        def check(path):
            now[0] += 2 if path.parent.name == "base" else 4
            return self.report

        self.check.side_effect = check
        with patch("time.perf_counter", side_effect=lambda: now[0]), \
                patch.object(opt, "cleanup", wraps=opt.cleanup) as cleanup:
            result = opt.optimize(self.source, limits)
        self.assertEqual(cleanup.call_args.args[2]["max_seconds"], 3)
        self.assertTrue(result["profile"]["timed_out"])
        self.assertEqual(result["profile"]["trials"], 1)
        self.assertEqual(result["profile"]["validated"], 1)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["plan"]["review_hash"], opt.review_hash(result["plan"], limits))

    def test_deadline_before_trials(self):
        now = [0.]
        def check(path):
            now[0] += 2
            return self.report
        self.check.side_effect = check
        with patch("time.perf_counter", side_effect=lambda: now[0]):
            result = opt.optimize(self.source, dict(max_seconds=1), self.output)
        self.assertTrue(result["profile"]["timed_out"])
        self.assertEqual(result["profile"]["trials"], 0)
        self.assertEqual(result["status"], "rejected")
        self.assertFalse(self.output.exists())

    def test_changed_intermediate_aborts(self):
        original = opt._round
        def tamper(*args):
            expansion = original(*args)
            expansion["candidate"].with_suffix(".kicad_dru").write_text("changed")
            return expansion
        with patch.object(opt, "_round", side_effect=tamper), self.assertRaisesRegex(ValueError, "intermediate"):
            opt.optimize(self.source, dict(max_rounds=2), self.output)
        self.assertFalse(self.output.exists())

    def test_worker_failure_aborts_export(self):
        self.check.side_effect = [self.report, self.report, ValueError("incomplete")]
        with self.assertRaisesRegex(ValueError, "incomplete"):
            opt.optimize(self.source, dict(workers=2), self.output)
        self.assertFalse(self.output.exists())
