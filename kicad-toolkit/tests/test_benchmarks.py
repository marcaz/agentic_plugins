"""Benchmark tests using KiCad Python and locally generated project copies."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pcbnew

import benchmarks
import core
import optimization
import validation


def _board_at(path):
    board = pcbnew.BOARD()
    net = pcbnew.NETINFO_ITEM(board, "/Benchmark")
    board.Add(net)
    for start, end in (((1, 2), (1, 3)), ((1, 3), (6, 3)), ((6, 3), (6, 4))):
        track = pcbnew.PCB_TRACK(board)
        track.SetStart(pcbnew.VECTOR2I(*(axis * 1_000_000 for axis in start)))
        track.SetEnd(pcbnew.VECTOR2I(*(axis * 1_000_000 for axis in end)))
        track.SetNet(net)
        track.SetWidth(200_000)
        track.SetLayer(pcbnew.F_Cu)
        board.Add(track)
    if not pcbnew.SaveBoard(str(path), board, True):
        raise RuntimeError("Could not create the benchmark test board")
    path.with_suffix(".kicad_pro").write_text("{}", encoding="utf-8")
    path.with_suffix(".kicad_sch").write_text("(kicad_sch)", encoding="utf-8")


class BenchmarkTests(unittest.TestCase):
    def test_fixture_discovery(self):
        root = Path("demo root")
        private = Path("private board.kicad_pcb")
        fixtures = dict(benchmarks._fixtures({"demos_dir": root, "fixture": private}))
        self.assertEqual(list(fixtures), ["mixer", "pic_programmer", "StickHub", "CM5_MINIMA_3", "private"])
        self.assertTrue(all(path.is_relative_to(root) for name, path in fixtures.items() if name != "private"))
        self.assertEqual(fixtures["private"], private)

    def test_geometry_distinguishes_gap_from_split_and_enforces_scope(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "board.kicad_pcb"
            _board_at(path)
            board = core.load(path)
            trace, = benchmarks._traces(board, {}, 1_000_000)
            pristine = benchmarks._straight_geometry(board, trace)
            self.assertFalse(benchmarks._traces(board, {"protected_nets": [trace.net]}, 1_000_000))
            self.assertFalse(benchmarks._traces(board, {"layers": [pcbnew.B_Cu]}, 1_000_000))

            for objective in ("opens", "tracks"):
                with self.subTest(objective=objective):
                    edited = core.load(path)
                    plan, midpoint = trace.defect(objective, 1_000_000)
                    core.apply(edited, plan, {})
                    self.assertFalse(benchmarks._merged_at(edited, trace, midpoint))
                    self.assertTrue(benchmarks._merged_at(board, trace, midpoint))
                    self.assertEqual(benchmarks._straight_geometry(edited, trace) == pristine,
                                     objective == "tracks")

    def test_run_checks_independent_repeats_and_preserves_input(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "private.kicad_pcb"
            _board_at(source)
            original = {file.name: file.read_bytes() for file in root.iterdir()}
            copied = []

            def metrics(path):
                board = core.load(path)
                tracks = list(board.GetTracks())
                length = sum(round(track.GetLength()) for track in tracks)
                return {"tracks": len(tracks), "vias": 0, "length_mm": length / 1_000_000,
                        "opens": int(length < 7_000_000), "violations": 0, "parity": 0}

            def check(path):
                self.assertNotEqual(path, source)
                return {"unconnected_items": [{}] * metrics(path)["opens"],
                        "violations": [], "schematic_parity": []}

            def optimize(path, constraints, out):
                self.assertEqual(constraints["nets"], ["/Benchmark"])
                self.assertEqual(constraints["layers"], [pcbnew.F_Cu])
                self.assertEqual(constraints["max_candidates"], 1)
                copied.append(path)
                candidate = core.copy_project(path, out)
                candidate.write_bytes(original[source.name])
                return {"status": "accepted", "before": metrics(path), "after": metrics(candidate),
                        "plan": {"net": "/Benchmark", "objective": constraints["objective"]},
                        "trials": [{}], "geometry_hash": core.geometry_hash(core.load(candidate))}

            with (patch.object(benchmarks, "_fixtures", return_value=[("private", source)]),
                  patch.object(validation, "check", side_effect=check),
                  patch.object(optimization, "optimize", side_effect=optimize)):
                quick = benchmarks.run({"max_candidates": 1})
                result = benchmarks.run({"mode": "full", "repeats": 2, "max_candidates": 1})

                def unstable_optimize(path, constraints, out):
                    return {**optimize(path, constraints, out), "geometry_hash": str(len(copied))}

                with patch.object(optimization, "optimize", side_effect=unstable_optimize):
                    unstable = benchmarks.run({"max_candidates": 1})

            self.assertEqual(quick["status"], "passed", quick)
            self.assertEqual(len(quick["fixtures"][0]["cases"]), 1)
            self.assertEqual(result["status"], "passed", result)
            self.assertEqual([case["objective"] for case in result["fixtures"][0]["cases"]], ["opens", "tracks"])
            self.assertEqual(unstable["status"], "failed", unstable)
            self.assertFalse(unstable["fixtures"][0]["cases"][0]["deterministic"])
            self.assertEqual(len(copied), len(set(copied)))
            self.assertTrue(all(not path.exists() for path in copied))
            self.assertEqual(original, {file.name: file.read_bytes() for file in root.iterdir()})
            json.dumps(result, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
