"""Run independent DRC processes on private copies. Keep pcbnew on the main thread."""
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
import shutil
import time

from core import copy_project, digest, fingerprint, require, stage


@dataclass
class Snapshot:
    path: Path
    key: str
    signature: str
    report: dict = field(default_factory=dict)
    metrics: dict = field(default_factory=dict)
    history: list = field(default_factory=list)
    copper: dict = field(default_factory=dict)

    def verify(self):
        require(fingerprint(self.path) == self.key, "Validated intermediate project changed")


def _checked(path):
    from validation import check
    start = time.perf_counter()
    return check(path), time.perf_counter() - start


class Search:
    def __init__(self, root, pool, limits, start, explicit):
        self.root, self.pool, self.limits = root, pool, limits
        self.start = start
        self.deadline = start + limits["max_seconds"] if limits["max_seconds"] else None
        self.rounds = 1 if explicit else limits.get("max_rounds", 1)
        self.multi = self.rounds > 1
        self.greedy = self.multi and limits["beam_width"] == 1 and limits["strategy"] != "reroute"
        self.cache = OrderedDict()
        self.projects = set()
        self.profile = dict(workers=limits["workers"], beam_width=limits["beam_width"],
                            rounds=0, generated=0, trials=0, duplicates=0, cache_hits=0,
                            drc_runs=0, validated=0, accepted=0, timed_out=False,
                            proposal_seconds=0., stage_seconds=0., drc_seconds=0.,
                            validation_seconds=0.)

    def summary(self):
        self.profile["total_seconds"] = time.perf_counter() - self.start
        return {key: round(value, 6) if type(value) is float else value
                for key, value in self.profile.items()}

    def expired(self):
        # Cooperative deadline. Never interrupt a running KiCad check or reuse
        # partial results. A batch contains at most one check per worker.
        if self.deadline is not None and time.perf_counter() >= self.deadline:
            self.profile["timed_out"] = True
        return self.profile["timed_out"]

    def _remember(self, key, checked):
        report, seconds = checked
        self.profile["drc_runs"] += 1
        self.profile["drc_seconds"] += seconds  # Sum of process times, may exceed wall time.
        self.cache[key] = report
        if len(self.cache) > 16:
            self.cache.popitem(last=False)
        return report

    def baseline(self, initial):
        from validation import metrics
        initial.report = self._remember(initial.key, _checked(initial.path))
        initial.metrics = metrics(initial.path, initial.report)

    def prune(self, keep):
        retained = {state.path for state in keep}
        for path in self.projects - retained:
            self.discard(path)

    def discard(self, path):
        # Only directories allocated by _stage under this search's temp root.
        require(path in self.projects and path.parent.parent == self.root, "Unexpected candidate path")
        shutil.rmtree(path.parent)
        self.projects.remove(path)

    def _stage(self, parent, plan, limits, trial):
        if plan.get("source_hash", parent.key) != parent.key:
            trial["reasons"] = ["Stale project"]
            return None
        start = time.perf_counter()
        target = copy_project(parent.path, self.root / str(self.profile["trials"]))
        self.projects.add(target)
        require(fingerprint(target) == parent.key, "Validated intermediate project changed")
        try:
            signature = stage(target, plan, limits)
        except (ValueError, KeyError, TypeError, OverflowError) as error:
            trial["reasons"] = [str(error)]
            self.discard(target)
            return None
        finally:
            self.profile["stage_seconds"] += time.perf_counter() - start
        return Snapshot(target, fingerprint(target), signature)

    def _batch(self, parent, limits, batch):
        from validation import validate
        pending = {}
        for trial, _, target in batch:
            if self.expired():
                trial["reasons"] = ["Search time budget exhausted"]
            elif target.key in self.cache:
                self.profile["cache_hits"] += 1
                target.report = self.cache[target.key]
            elif target.key in pending:
                self.profile["cache_hits"] += 1
            else:
                pending[target.key] = self.pool.submit(_checked, target.path)

        # Resolve all launched checks, including speculative ones, before
        # selecting a candidate or deleting anything. Check failures propagate.
        reports = {key: self._remember(key, future.result()) for key, future in pending.items()}
        passing = []
        for trial, plan, target in batch:
            if "reasons" in trial:
                self.discard(target.path)
                continue
            if target.key in reports:
                target.report = reports[target.key]
            target.verify()
            start = time.perf_counter()
            verdict = validate(parent.path, target.path, parent.report, target.report, plan, limits)
            self.profile["validation_seconds"] += time.perf_counter() - start
            self.profile["validated"] += 1
            trial.update(accepted=verdict["accepted"], reasons=verdict["reasons"], after=verdict["after"])
            if trial["accepted"]:
                target.metrics = verdict["after"]
                self.profile["accepted"] += 1
                passing.append((trial, plan, target))
            else:
                self.discard(target.path)
        return passing

    def evaluate(self, parent, limits, candidates, trials):
        iterator = iter(candidates)
        seen = set()
        batch = []
        for _ in range(limits["max_candidates"]):
            if self.expired():
                break
            start = time.perf_counter()
            plan = next(iterator, None)
            self.profile["proposal_seconds"] += time.perf_counter() - start
            if plan is None or self.expired():
                break
            self.profile["generated"] += 1
            key = digest(plan)
            if key in seen:
                self.profile["duplicates"] += 1
                continue
            seen.add(key)
            trial = dict(index=len(trials), net=plan["net"], objective=plan["objective"], accepted=False)
            trials.append(trial)
            self.profile["trials"] += 1
            target = self._stage(parent, plan, limits, trial)
            if target:
                batch.append((trial, plan, target))
            if len(batch) == limits["workers"]:
                yield from self._batch(parent, limits, batch)
                batch = []
        if batch:
            yield from self._batch(parent, limits, batch)
