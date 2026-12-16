"""Run repeatable copper repair benchmarks on disposable KiCad projects.

Benchmark settings are ``mode`` (quick or full), ``repeats`` (at least two),
``fixture`` (optional extra .kicad_pcb), and ``demos_dir`` (optional override).
Quick mode opens one trace per fixture. Full also splits a trace without
changing its copper coverage. Optimizer limits apply to target selection.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from math import gcd
import os
from pathlib import Path
from subprocess import SubprocessError
import sys
from tempfile import TemporaryDirectory
from time import perf_counter


DEMO_BOARDS = {
    "mixer": "multichannel/multichannel_mixer.kicad_pcb",
    "pic_programmer": "pic_programmer/pic_programmer.kicad_pcb",
    "StickHub": "stickhub/StickHub.kicad_pcb",
    "CM5_MINIMA_3": "cm5_minima/CM5_MINIMA_3.kicad_pcb",
}
LIMITS = ("nets", "protected_nets", "layers", "max_added_length_mm",
          "max_added_vias", "max_candidates")
NM_PER_MM = 1_000_000
DRC_SECTIONS = {"opens": "unconnected_items", "violations": "violations",
                "parity": "schematic_parity"}


@dataclass(frozen=True)
class Trace:
    uid: str
    net: str
    layer: int
    width: int
    start: tuple[int, int]
    end: tuple[int, int]

    def defect(self, objective, gap_nm):
        axis = int(self.start[0] == self.end[0])
        mid = list(self.start)
        mid[axis] = (self.start[axis] + self.end[axis]) // 2
        left, right = mid.copy(), mid.copy()
        if objective == "opens":
            left[axis] -= gap_nm // 2
            right[axis] += gap_nm - gap_nm // 2
        return ({"net": self.net, "objective": objective,
                 "edits": {self.uid: [list(self.start), left]},
                 "add": [{"layer": self.layer, "width": self.width,
                          "points": [right, list(self.end)]}]}, tuple(mid))


def _fixtures(constraints):
    cli = Path(os.environ.get("KICAD_CLI") or sys.executable).resolve()
    root = Path(constraints.get("demos_dir", cli.parent.parent / "share/kicad/demos"))
    yield from ((name, root / board) for name, board in DEMO_BOARDS.items())
    if constraints.get("fixture") is not None:
        yield "private", Path(constraints["fixture"])


def _traces(board, limits, gap_nm, flagged=()):
    """Prefer simple point-to-point nets with both ends of a trace attached."""
    anchors = Counter()
    net_sizes = Counter()
    tracks = list(board.GetTracks())
    for item in tracks:
        net, kind = item.GetNetname(), item.GetClass()
        net_sizes[net] += 1
        if kind == "PCB_VIA":
            for layer in item.GetLayerSet().CuStack():
                anchors[net, layer, tuple(item.GetPosition())] += 1
        else:
            for point in (item.GetStart(), item.GetEnd()):
                anchors[net, item.GetLayer(), tuple(point)] += 1
    for footprint in board.GetFootprints():
        for pad in footprint.Pads():
            for layer in pad.GetLayerSet().CuStack():
                anchors[pad.GetNetname(), layer, tuple(pad.GetPosition())] += 1

    allowed_nets = set(limits.get("nets", net_sizes)) - set(limits.get("protected_nets", ()))
    layers = set(limits.get("layers", board.GetEnabledLayers().CuStack()))
    zoned = {zone.GetNetname() for zone in board.Zones()}
    ranked = []
    for track in tracks:
        net, layer = track.GetNetname(), track.GetLayer()
        if (track.GetClass() != "PCB_TRACK" or not net or net not in allowed_nets
                or layer not in layers or track.IsLocked() or track.GetParentGroup()):
            continue
        start, end = sorted((tuple(track.GetStart()), tuple(track.GetEnd())))
        if start[0] != end[0] and start[1] != end[1]:
            continue
        length = end[0] - start[0] + end[1] - start[1]
        width = track.GetWidth()
        if length < max(4 * width, 2 * gap_nm, 2) or (gap_nm and gap_nm <= width):
            continue
        attached = sum(anchors[net, layer, point] > 1 for point in (start, end))
        if gap_nm and attached < 2:
            continue
        trace = Trace(track.m_Uuid.AsString(), net, layer, width, start, end)
        rank = (trace.uid in flagged, net in zoned, -attached, net_sizes[net], -length,
                net, layer, start, end, trace.uid)
        ranked.append((rank, trace))
    return [trace for _, trace in sorted(ranked)]


def _straight_geometry(board, trace):
    """Compare target copper coverage independent of collinear segmentation."""
    fixed = []
    lines = defaultdict(list)
    for item in board.GetTracks():
        kind, net, layer = item.GetClass(), item.GetNetname(), item.GetLayer()
        start, end = sorted((tuple(item.GetStart()), tuple(item.GetEnd())))
        locked = bool(item.IsLocked() or item.GetParentGroup())
        if kind == "PCB_TRACK" and net == trace.net and layer == trace.layer and not locked:
            dx, dy = end[0] - start[0], end[1] - start[1]
            divisor = gcd(dx, dy)
            if divisor:
                dx, dy = dx // divisor, dy // divisor
                lines[item.GetWidth(), dx, dy, dx * start[1] - dy * start[0]].append((start, end))
                continue
        if kind == "PCB_VIA":
            details = (item.GetViaType(), item.TopLayer(), item.BottomLayer(), item.GetDrillValue(),
                       tuple((layer, item.GetWidth(layer)) for layer in item.GetLayerSet().CuStack()))
        else:
            details = (item.GetWidth(), tuple(item.GetMid()) if kind == "PCB_ARC" else ())
        fixed.append((item.m_Uuid.AsString(), kind, net, layer, start, end, locked, details))

    coverage = []
    for line, intervals in sorted(lines.items()):
        merged = []
        for start, end in sorted(intervals):
            if merged and start <= merged[-1][1]:
                merged[-1] = merged[-1][0], max(end, merged[-1][1])
            else:
                merged.append((start, end))
        coverage.append((line, tuple(merged)))
    footprints = sorted((fp.m_Uuid.AsString(), tuple(fp.GetPosition()), fp.GetOrientationDegrees(), fp.GetLayer())
                        for fp in board.GetFootprints())
    return sorted(fixed), coverage, footprints


def _merged_at(board, trace, midpoint):
    axis = int(trace.start[0] == trace.end[0])
    fixed = 1 - axis
    for item in board.GetTracks():
        if (item.GetClass() != "PCB_TRACK" or item.GetNetname() != trace.net
                or item.GetLayer() != trace.layer or item.GetWidth() != trace.width):
            continue
        start, end = sorted((tuple(item.GetStart()), tuple(item.GetEnd())))
        if start[fixed] == end[fixed] == midpoint[fixed] and start[axis] < midpoint[axis] < end[axis]:
            return True
    return False


def _drc_counts(report):
    return {metric: len(report.get(section, ())) for metric, section in DRC_SECTIONS.items()}


def _trial_count(result):
    trials = result["trials"]
    return trials if isinstance(trials, int) else len(trials)


def _prepare(path, work, board, report, limits, objective, mode, copy_project, stage, check):
    gap_nm = 0
    if objective == "opens":
        gap_nm = min(NM_PER_MM, int(limits.get("max_added_length_mm", 1) * NM_PER_MM))
        if gap_nm <= 0:
            return None, "Length budget excludes gap repair", 0
    tried = 0
    baseline = _drc_counts(report)
    flagged = {item.get("uuid") for finding in report["violations"] for item in finding.get("items", ())}
    for trace in _traces(board, limits, gap_nm, flagged)[:(4 if mode == "quick" else 12)]:
        tried += 1
        damaged = copy_project(path, work / f"{objective}-defect-{tried}")
        plan, midpoint = trace.defect(objective, gap_nm)
        scoped = {**limits, "nets": [trace.net], "layers": [trace.layer],
                  "movable": [], "max_added_vias": 0, "objective": objective}
        stage(damaged, plan, scoped)
        injected = _drc_counts(check(damaged))
        if objective == "opens":
            valid = (injected["opens"] == baseline["opens"] + 1 and injected["parity"] == baseline["parity"]
                     and injected["violations"] >= baseline["violations"])
        else:
            valid = injected == baseline
        if valid:
            return (damaged, trace, midpoint, scoped, injected), None, tried
    return None, "No eligible trace produced the expected DRC change", tried


def _case(path, work, board, report, limits, objective, mode, repeats, api):
    copy_project, load, stage, check, optimize = api
    start = perf_counter()
    prepared, reason, tried = _prepare(path, work, board, report, limits, objective,
                                       mode, copy_project, stage, check)
    case = {"objective": objective, "injection_attempts": tried,
            "setup_seconds": round(perf_counter() - start, 6)}
    if prepared is None:
        return {**case, "status": "skipped" if tried == 0 else "failed", "reason": reason}
    damaged, trace, midpoint, scoped, injected = prepared
    baseline = _drc_counts(report)
    pristine_geometry = _straight_geometry(board, trace)
    summaries = []
    for number in range(repeats):
        input_path = copy_project(damaged, work / f"{objective}-input-{number}")
        output = work / f"{objective}-output-{number}"
        start = perf_counter()
        result = optimize(input_path, dict(scoped), output)
        elapsed = round(perf_counter() - start, 6)
        before, after = result["before"], result["after"]
        accepted = result["status"] == "accepted"
        candidate = output / input_path.name
        restored = False
        if accepted and candidate.is_file():
            edited = load(candidate)
            restored = (_straight_geometry(edited, trace) == pristine_geometry
                        and (objective != "tracks" or _merged_at(edited, trace, midpoint)))
        summary = {"status": result["status"], "before": before, "after": after,
                   "plan": result["plan"], "trials": _trial_count(result),
                   "geometry_hash": result["geometry_hash"], "geometry_restored": restored,
                   "seconds": elapsed}
        if not accepted:
            summary["reason"] = result.get("reason", "Optimizer rejected the defect repair")
            if isinstance(result["trials"], list):
                summary["trial_reasons"] = [trial.get("reasons", []) for trial in result["trials"]]
        summaries.append(summary)

    signatures = [{key: value for key, value in run.items() if key != "seconds"} for run in summaries]
    deterministic = all(run == signatures[0] for run in signatures[1:])
    successful = all(
        run["status"] == "accepted" and run["geometry_restored"]
        and run["after"][objective] < run["before"][objective]
        and all(run["before"][key] == value for key, value in injected.items())
        and all(run["after"][key] <= value for key, value in baseline.items())
        for run in summaries
    )
    return {**case, "status": "passed" if deterministic and successful else "failed",
            "net": trace.net, "layer": trace.layer, "injected": injected,
            "deterministic": deterministic, "runs": summaries}


def run(constraints: dict) -> dict:
    """Benchmark all installed fixtures and return JSON-serializable results."""
    from core import copy_project, load, stage
    from optimization import optimize
    from validation import check

    mode = constraints.get("mode", "quick")
    if mode not in ("quick", "full"):
        raise ValueError("Benchmark mode must be quick or full")
    repeats = constraints.get("repeats", 2 if mode == "quick" else 3)
    if type(repeats) is not int or repeats < 2:
        raise ValueError("Benchmark repeats must be an integer of at least two")
    limits = {key: constraints[key] for key in LIMITS if key in constraints}
    objectives = ("opens",) if mode == "quick" else ("opens", "tracks")
    api = copy_project, load, stage, check, optimize

    started = perf_counter()
    fixtures = []
    for name, source in _fixtures(constraints):
        fixture = {"name": name}
        fixtures.append(fixture)
        if not source.is_file():
            fixture.update(status="failed" if name == "private" else "skipped", reason="Board not found")
            continue
        start = perf_counter()
        with TemporaryDirectory(prefix="kicad-benchmark-") as temporary:
            work = Path(temporary)
            try:
                path = copy_project(source, work / "pristine")
                board = load(path)
                drc_start = perf_counter()
                report = check(path)
                fixture.update(baseline=_drc_counts(report), baseline_drc_seconds=round(perf_counter() - drc_start, 6))
                cases = []
                for objective in objectives:
                    try:
                        cases.append(_case(path, work, board, report, limits, objective, mode, repeats, api))
                    except (ValueError, RuntimeError, OSError, SubprocessError) as exc:
                        cases.append({"objective": objective, "status": "failed", "reason": str(exc)})
                statuses = {case["status"] for case in cases}
                fixture.update(status="failed" if "failed" in statuses else
                               "passed" if "passed" in statuses else "skipped", cases=cases)
            except (ValueError, RuntimeError, OSError, SubprocessError) as exc:
                fixture.update(status="failed", reason=str(exc))
        fixture["seconds"] = round(perf_counter() - start, 6)

    statuses = {fixture["status"] for fixture in fixtures}
    return {"status": "passed" if "passed" in statuses and "failed" not in statuses else "failed",
            "mode": mode, "repeats": repeats, "fixtures": fixtures,
            "seconds": round(perf_counter() - started, 6)}
