"""Prepare a fresh disposable editor fixture. This command never connects to IPC."""
import json
from pathlib import Path
import tempfile

from benchmarks import _fixtures, _prepare
from core import copy_project, fingerprint, load, require, stage
from validation import check


def prepare():
    source = dict(_fixtures({}))["mixer"]
    with tempfile.TemporaryDirectory(prefix="ki-inject-") as root:
        work = Path(root)
        base = copy_project(source, work / "pristine")
        report = check(base)
        require(not report["unconnected_items"], "Expected a connected mixer demo")
        prepared, reason, _ = _prepare(base, work, load(base), report,
                                       {"max_added_length_mm": 1, "max_candidates": 1},
                                       "opens", "quick", copy_project, stage, check)
        require(prepared, reason)
        damaged, _, _, limits, counts = prepared
        folder = Path(tempfile.mkdtemp(prefix="ki-live-"))
        project = copy_project(damaged, folder / "disposable")
        require(fingerprint(project) == fingerprint(damaged), "Fixture copy changed")
        config = folder / "constraints.json"
        config.write_text(json.dumps(limits), encoding="utf-8")
        return {"source":str(project), "constraints":str(config), "before":counts,
                "review":str(folder / "review.json"), "out":str(folder / "candidate")}


if __name__ == "__main__":
    print(json.dumps(prepare()))
