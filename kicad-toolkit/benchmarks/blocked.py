"""Compare classic and dense on matched, DRC-verified synthetic fixtures."""

from pathlib import Path
from statistics import median
from subprocess import SubprocessError
from tempfile import TemporaryDirectory
from time import perf_counter

import pcbnew as k

import core
from geometry import BoardGeometry
from optimization import proposals
from optimization.settings import settings
import validation

from .blocked_fixtures import FIXTURES, NM, TARGET, build


_REPEATS = 5
_STRATEGIES = ("classic", "dense")
_PHASES = ("copy_load", "proposal", "stage", "drc", "validation", "total")
_ERRORS = (ValueError, KeyError, TypeError, RuntimeError, OSError, SubprocessError)


def _prepare(fixture, folder):
    started = perf_counter()
    path = build(fixture, folder)
    snapshot = core.fingerprint(path)
    board = core.load(path)
    terminals = {p.GetParentFootprint().GetReference(): p for p in board.GetPads()
                 if p.GetNetname() == TARGET}
    a, b = terminals["J1"], terminals["J2"]
    expected_end_layer = k.B_Cu if fixture.name == "opposite_sides" else k.F_Cu
    core.require(set(a.GetLayerSet().CuStack()) == {k.F_Cu}
                 and set(b.GetLayerSet().CuStack()) == {expected_end_layer},
                 "Unexpected terminal copper layers")
    geometry = BoardGeometry(board)
    width = board.GetDesignSettings().GetCurrentTrackWidth()
    core.require(not geometry.legal_segment(TARGET, k.F_Cu, tuple(a.GetPosition()),
                                           tuple(b.GetPosition()), width, 0),
                 "The front-side airwire is unobstructed")
    drc_started = perf_counter()
    report = validation.check(path)
    drc_seconds = perf_counter() - drc_started
    before = validation.metrics(path, report)
    core.require((before["opens"], before["violations"], before["parity"]) == (1, 0, 0),
                 f"Expected exactly one open and clean DRC/parity, got {before}")
    expected_pads = {p.m_Uuid.AsString() for p in (a, b)}
    core.require({item["uuid"] for item in report["unconnected_items"][0]["items"]} == expected_pads,
                 "DRC found an open between unexpected items")
    core.require(core.fingerprint(path) == snapshot, "Fixture changed during baseline check")
    timings = {"baseline": round(perf_counter() - started, 6), "baseline_drc": round(drc_seconds, 6)}
    return path, snapshot, report, before, timings


def _trial(fixture, baseline, folder, strategy, drc_cache=None):
    path, snapshot, report, before, _ = baseline
    limits = settings(dict(fixture.constraints(), strategy=strategy))
    phases = dict.fromkeys(_PHASES)
    started = perf_counter()
    target = core.copy_project(path, folder)
    core.require(core.fingerprint(target) == snapshot, "Unmatched benchmark input")
    board = core.load(target)
    initial_geometry = core.geometry_hash(board)
    phases["copy_load"] = perf_counter() - started

    phase = perf_counter()
    plan = next(proposals(board, report, limits), None)
    phases["proposal"] = perf_counter() - phase
    core.require(core.geometry_hash(board) == initial_geometry, "Planner modified benchmark input")
    result = {"status": "no_proposal", "after": before, "source_hash": snapshot, "drc_reused": False}
    if plan is not None:
        core.require(plan["net"] == TARGET and plan["objective"] == "opens",
                     "Planner changed the repair net or objective")
        core.require(not any(plan.get(field) for field in ("edits", "moves", "changes")),
                     "Fixture requires an additive, single-net repair")
        phase = perf_counter()
        signature = core.stage(target, plan, limits)
        candidate_hash = core.fingerprint(target)
        phases["stage"] = perf_counter() - phase
        after_report = None if drc_cache is None else drc_cache.get(candidate_hash)
        if after_report is None:
            phase = perf_counter()
            after_report = validation.check(target)
            phases["drc"] = perf_counter() - phase
            if drc_cache is not None:
                drc_cache[candidate_hash] = after_report
        else:
            result["drc_reused"] = True
        phase = perf_counter()
        # The validator verifies the report binding against the actual trial copy.
        verdict = validation.validate(path, target, report, after_report, plan, limits)
        core.require(core.fingerprint(target) == candidate_hash, "Candidate changed after DRC")
        phases["validation"] = perf_counter() - phase
        after = verdict["after"]
        reasons = list(verdict["reasons"])
        if after and (after["opens"], after["violations"], after["parity"]) != (0, 0, 0):
            reasons.append("Expected zero opens, DRC violations and schematic parity findings")
        if after and after["vias"] - before["vias"] != fixture.vias:
            reasons.append(f"Expected {fixture.vias} added vias")
        if after and round(after["length_mm"] * NM) - round(before["length_mm"] * NM) > fixture.length_mm * NM:
            reasons.append("Copper growth exceeded fixture budget")
        accepted = verdict["accepted"] and not reasons
        result.update(status="accepted" if accepted else "failed", after=after, reasons=reasons,
                      plan_hash=core.digest(plan), geometry_hash=signature)
    core.require(core.fingerprint(path) == snapshot, "Benchmark baseline changed during trial")
    phases["total"] = perf_counter() - started
    result["seconds"] = {name: None if value is None else round(value, 6) for name, value in phases.items()}
    return result


def _summarize(pairs):
    summary = {}
    for strategy in _STRATEGIES:
        runs = [pair[strategy] for pair in pairs]
        outcomes = [{key: value for key, value in run.items() if key not in ("seconds", "drc_reused")}
                    for run in runs]
        medians = {}
        for phase in _PHASES:
            samples = [run["seconds"][phase] for run in runs if run["seconds"][phase] is not None]
            medians[phase] = round(median(samples), 6) if samples else None
        summary[strategy] = {"accepted": sum(run["status"] == "accepted" for run in runs),
                             "deterministic": all(outcome == outcomes[0] for outcome in outcomes),
                             "candidate_drc_runs": sum(run["seconds"]["drc"] is not None for run in runs),
                             "median_seconds": medians}
    # A rejected search has less work to do. Compare end-to-end times only
    # across pairs where both strategies produced a validated repair.
    accepted_pairs = [pair for pair in pairs
                      if all(pair[strategy]["status"] == "accepted" for strategy in _STRATEGIES)]
    deltas = [pair["dense"]["seconds"]["total"] - pair["classic"]["seconds"]["total"]
              for pair in accepted_pairs if pair["dense"].get("drc_reused") == pair["classic"].get("drc_reused")]
    return {"strategies": summary, "both_accepted": len(accepted_pairs),
            "median_dense_minus_classic_seconds": round(median(deltas), 6) if deltas else None}


def _run_fixture(fixture, index, root):
    case = {"name": fixture.name, "description": fixture.description,
            "constraints": fixture.constraints(), "pairs": []}
    try:
        baseline = _prepare(fixture, root / fixture.name)
        case.update(before=baseline[3], setup_seconds=baseline[4])
        # Give each strategy an independent cold check. Reuse complete reports
        # only for byte-identical candidates, while timing every fresh proposal,
        # write and validation against that report.
        drc_cache = {strategy: {} for strategy in _STRATEGIES}
        for repeat in range(_REPEATS):
            order = _STRATEGIES if (repeat + index) % 2 == 0 else _STRATEGIES[::-1]
            pair = {"repeat": repeat + 1, "order": list(order)}
            case["pairs"].append(pair)
            for strategy in order:
                work = root / f"{fixture.name}-{repeat}-{strategy}"
                pair[strategy] = _trial(fixture, baseline, work, strategy, drc_cache[strategy])
        summary = _summarize(case["pairs"])
        passed = (summary["strategies"]["dense"]["accepted"] == _REPEATS
                  and all(item["deterministic"] for item in summary["strategies"].values())
                  and all(pair["classic"]["status"] != "failed" for pair in case["pairs"]))
        case.update(status="passed" if passed else "failed", comparison=summary)
    except _ERRORS as exc:
        case.update(status="failed", reason=str(exc))
    return case


def _performance(fixtures):
    """Compare complete matched sweeps only. Never count skipped work as a speedup."""
    if not fixtures or any(f["status"] != "passed" or len(f["pairs"]) != _REPEATS for f in fixtures):
        return None
    totals = {s: [] for s in _STRATEGIES}
    for i in range(_REPEATS):
        pairs = [f["pairs"][i] for f in fixtures]
        if any(p["classic"].get("drc_reused") != p["dense"].get("drc_reused") or
               any(p[s]["status"] != "accepted" for s in _STRATEGIES) for p in pairs):
            return None
        for s in _STRATEGIES:
            totals[s].append(round(sum(p[s]["seconds"]["total"] for p in pairs), 6))
    times = {s: median(values) for s, values in totals.items()}
    if not times["classic"]:
        return None
    fraction = 1 - times["dense"] / times["classic"]
    return dict(sweep_seconds=totals, median_seconds=times, reduction_percent=round(100*fraction, 2),
                target_met=fraction >= 0.25, cache="Separate per strategy and fixture, exact project match")


def run():
    """Return a JSON-serializable benchmark report. All files are disposable."""
    started = perf_counter()
    with TemporaryDirectory(prefix="ki-blocked-") as work:
        fixtures = [_run_fixture(fixture, index, Path(work)) for index, fixture in enumerate(FIXTURES)]
    return {"mode": "blocked", "repeats": _REPEATS, "fixtures": fixtures,
            "performance": _performance(fixtures),
            "status": "passed" if all(case["status"] == "passed" for case in fixtures) else "failed",
            "seconds": round(perf_counter() - started, 6)}
