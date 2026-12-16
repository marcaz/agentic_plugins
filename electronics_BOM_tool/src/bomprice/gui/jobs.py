"""App-level job registry for long lookups. Framework-agnostic: no UI imports here.

A job outlives the page that started it, so a reload or a second tab picks up the running job.
The worker thread only writes plain fields (done/total/current/cancel flag); pages poll them.
"""
from __future__ import annotations

import itertools
import threading
import time
from dataclasses import dataclass, field
from typing import Any


class JobBusy(RuntimeError):
    """Another lookup is still running (one at a time protects the shared API quota)."""


@dataclass
class Job:
    id: int
    kind: str  # "bom" | "quick"
    params: dict[str, Any] = field(default_factory=dict)
    status: str = "running"  # running | done | cancelled | error
    done: int = 0
    total: int = 0
    current: str = ""
    error: str = ""
    result: Any = None  # whatever the runner stores (LookupResult, report, ...)
    started: float = field(default_factory=time.time)
    finished: float | None = None
    _cancel: threading.Event = field(default_factory=threading.Event, repr=False)

    # --- called from the worker thread ------------------------------------
    def update(self, done: int, total: int, mpn: str) -> None:
        self.done, self.total, self.current = done, total, mpn

    def should_cancel(self) -> bool:
        return self._cancel.is_set()

    # --- called from the UI -----------------------------------------------
    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancel_requested(self) -> bool:
        return self._cancel.is_set()

    @property
    def running(self) -> bool:
        return self.status == "running"

    @property
    def fraction(self) -> float:
        return self.done / self.total if self.total else 0.0

    def label(self) -> str:
        if not self.total:
            return "starting..."
        return f"{self.done}/{self.total}" + (f" – {self.current}" if self.current else "")


class JobManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self.current: Job | None = None
        self.last: dict[str, Job] = {}  # latest finished-or-running job per kind

    def start(self, kind: str, **params: Any) -> Job:
        with self._lock:
            if self.current and self.current.running:
                raise JobBusy(f"A {self.current.kind} lookup is already running ({self.current.label()})")
            job = Job(next(self._ids), kind, params)
            self.current = job
            self.last[kind] = job
            return job

    def finish(self, job: Job, result: Any = None, error: str = "") -> None:
        job.result = result
        job.error = error
        job.finished = time.time()
        if error:
            job.status = "error"
        elif job.cancel_requested:
            job.status = "cancelled"
        else:
            job.status = "done"

    def busy(self) -> bool:
        return bool(self.current and self.current.running)
