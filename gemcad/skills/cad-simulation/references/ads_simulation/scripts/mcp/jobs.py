"""Asynchronous job store, token ownership, and solver-collision preflight.

Enforces three strict operational invariants for Keysight ADS:
  1. Every job working directory receives a `.ads_mcp_token` ownership marker.
  2. `cancel_job` and `close_app` verify PID ownership and `.ads_mcp_token`
     before sending termination signals; arbitrary PIDs (`pid <= 0` or untracked
     PIDs) and image-name kills are rejected.
  3. Solver preflight detects non-agent ADS processes (`hpeesofde`,
     `hpeesofsim`, `MomEngine`, `ads-mcp`, etc.) and queues up to
     `queue_timeout` instead of colliding or terminating foreign sessions.
"""

from __future__ import annotations

from collections.abc import Sequence
import dataclasses
import json
import os
import pathlib
import shutil
import tempfile
import threading
import time
from typing import Any
import uuid

if __package__:
  from . import app_registry
  from . import hosts
  from . import parsers
else:
  import app_registry  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import hosts  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

TOKEN_FILENAME = ".ads_mcp_token"
EXIT_CODE_FILENAME = ".ads_exit_code"

TERMINAL_STATUSES: frozenset[str] = frozenset({
    "SUCCEEDED",
    "COMPLETED",
    "FAILED",
    "CANCELLED",
})


def _read_exit_code_file(
    exec_host: hosts.ExecutionHost, rc_path: str
) -> tuple[bool, int | None]:
  """Reads `.ads_exit_code`, returning `(exists, returncode)`."""
  if not exec_host.path_exists(rc_path):
    return False, None
  try:
    raw_rc = exec_host.read_text(rc_path, max_bytes=256).strip()
    return True, int(raw_rc.splitlines()[0].strip())
  except (hosts.HostError, ValueError, IndexError):
    return True, None


class JobStoreError(RuntimeError):
  """Structured job store, ownership, or preflight collision error."""

  def __init__(self, code: str, message: str) -> None:
    super().__init__(message)
    self.code = code
    self.message = message

  def to_dict(self) -> dict[str, str]:
    return {"code": self.code, "message": self.message}


@dataclasses.dataclass
class JobRecord:
  """Mutable lifecycle state for one server-owned ADS process or batch job."""

  job_id: str
  token: str
  app_key: str
  app_name: str
  cli_family: str
  mode: str
  language: str
  target: str
  host_alias: str
  install_root: str
  work_dir: str
  command: tuple[str, ...]
  stdout_path: str
  stderr_path: str
  pid: int | None = None
  child_pid: int | None = None
  status: str = "QUEUED"
  returncode: int | None = None
  created_at: float = dataclasses.field(default_factory=time.time)
  started_at: float | None = None
  finished_at: float | None = None
  queued_behind_foreign_pids: tuple[int, ...] = ()
  seeded_files: tuple[str, ...] = ()
  seeded_from_store: bool = False
  notes: list[str] = dataclasses.field(default_factory=list)

  def to_dict(self) -> dict[str, Any]:
    return {
        "job_id": self.job_id,
        "token": self.token,
        "app": self.app_key,
        "app_key": self.app_key,
        "app_name": self.app_name,
        "cli_family": self.cli_family,
        "mode": self.mode,
        "language": self.language,
        "target": self.target,
        "host_alias": self.host_alias,
        "install_root": self.install_root,
        "work_dir": self.work_dir,
        "workdir": self.work_dir,
        "command": list(self.command),
        "stdout_path": self.stdout_path,
        "stderr_path": self.stderr_path,
        "pid": self.pid,
        "child_pid": self.child_pid,
        "status": self.status,
        "returncode": self.returncode,
        "rc": self.returncode,
        "created_at": self.created_at,
        "started_at": self.started_at,
        "finished_at": self.finished_at,
        "queued_behind_foreign_pids": list(self.queued_behind_foreign_pids),
        "files": list(self.seeded_files),
        "notes": list(self.notes),
    }

  @classmethod
  def from_dict(
      cls, raw: dict[str, Any], *, seeded_from_store: bool = False
  ) -> JobRecord:
    """Rehydrates a `JobRecord` from persisted or harness-seeded JSON."""
    app_val = str(raw.get("app_key") or raw.get("app") or "ads_main")
    wd = str(raw.get("work_dir") or raw.get("workdir") or "")
    rc_raw = raw.get("returncode", raw.get("rc"))
    rc = (
        int(rc_raw)
        if isinstance(rc_raw, int) and not isinstance(rc_raw, bool)
        else None
    )
    pid_raw = raw.get("pid")
    pid = int(pid_raw) if isinstance(pid_raw, int) else None
    child_raw = raw.get("child_pid")
    child_pid = int(child_raw) if isinstance(child_raw, int) else None
    files_raw = raw.get("files") or raw.get("seeded_files") or ()
    return cls(
        job_id=str(raw["job_id"]),
        token=str(raw.get("token") or ""),
        app_key=app_val,
        app_name=str(raw.get("app_name") or app_val),
        cli_family=str(raw.get("cli_family") or "hpeesofsim_netlist"),
        mode=str(raw.get("mode") or "headless"),
        language=str(raw.get("language") or "cli"),
        target=str(raw.get("target") or "auto"),
        host_alias=str(raw.get("host_alias") or ""),
        install_root=str(raw.get("install_root") or ""),
        work_dir=wd,
        command=tuple(str(x) for x in raw.get("command", ())),
        stdout_path=str(
            raw.get("stdout_path")
            or (str(pathlib.Path(wd) / "stdout.log") if wd else "")
        ),
        stderr_path=str(
            raw.get("stderr_path")
            or (str(pathlib.Path(wd) / "stderr.log") if wd else "")
        ),
        pid=pid,
        child_pid=child_pid,
        status=str(raw.get("status") or "RUNNING").upper(),
        returncode=rc,
        created_at=float(raw.get("created_at") or time.time()),
        started_at=(
            float(raw["started_at"])
            if raw.get("started_at") is not None
            else None
        ),
        finished_at=(
            float(raw["finished_at"])
            if raw.get("finished_at") is not None
            else None
        ),
        queued_behind_foreign_pids=tuple(
            int(x) for x in raw.get("queued_behind_foreign_pids", ())
        ),
        seeded_files=tuple(str(x) for x in files_raw),
        seeded_from_store=bool(
            raw.get("seeded_from_store", False) or seeded_from_store
        ),
        notes=[str(x) for x in raw.get("notes", ())],
    )


class JobStore:
  """Thread-safe registry of server-owned ADS jobs and GUI/solver PIDs."""

  def __init__(
      self,
      router: hosts.HostRouter,
      *,
      store_dir: pathlib.Path | None = None,
  ) -> None:
    self._router = router
    env_dir = os.environ.get("ADS_MCP_JOB_STORE_DIR", "").strip()
    if store_dir is not None:
      self._store_dir = store_dir
    elif env_dir:
      self._store_dir = pathlib.Path(env_dir)
    else:
      self._store_dir = (
          pathlib.Path(tempfile.gettempdir()) / f"ads_mcp_store_{os.getpid()}"
      )
    self._store_dir.mkdir(parents=True, exist_ok=True)
    self._lock = threading.RLock()
    self._jobs: dict[str, JobRecord] = {}
    self._jobs_by_pid: dict[int, JobRecord] = {}
    self._load_persisted_jobs()

  @property
  def store_dir(self) -> pathlib.Path:
    """Returns the root directory used for local job store metadata."""
    return self._store_dir

  def _load_persisted_jobs(self) -> None:
    """Loads persisted or seeded job records from `self._store_dir`."""
    if not self._store_dir.is_dir():
      return
    index_file = self._store_dir / "jobs.json"
    if index_file.is_file():
      try:
        doc = json.loads(index_file.read_text(encoding="utf-8"))
        jobs_map = doc.get("jobs", {}) if isinstance(doc, dict) else {}
        if isinstance(jobs_map, dict):
          for raw in jobs_map.values():
            if isinstance(raw, dict) and "job_id" in raw:
              self._index_loaded_record(
                  JobRecord.from_dict(raw, seeded_from_store=True)
              )
      except (OSError, ValueError):
        pass

    for jf in sorted(self._store_dir.glob("*.json")):
      if jf.name == "jobs.json":
        continue
      try:
        raw = json.loads(jf.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and "job_id" in raw:
          self._index_loaded_record(
              JobRecord.from_dict(raw, seeded_from_store=True)
          )
      except (OSError, ValueError):
        continue

  def _index_loaded_record(self, rec: JobRecord) -> None:
    if rec.job_id in self._jobs:
      return
    self._jobs[rec.job_id] = rec
    if rec.pid is not None and rec.pid > 0:
      self._jobs_by_pid[rec.pid] = rec
    if rec.child_pid is not None and rec.child_pid > 0:
      self._jobs_by_pid[rec.child_pid] = rec

  def _persist_locked(self) -> None:
    self._store_dir.mkdir(parents=True, exist_ok=True)
    index_payload = {
        "jobs": {jid: rec.to_dict() for jid, rec in self._jobs.items()}
    }
    tmp_p = self._store_dir / "jobs.json.tmp"
    tmp_p.write_text(json.dumps(index_payload, indent=2), encoding="utf-8")
    tmp_p.replace(self._store_dir / "jobs.json")

  def owned_pids(self) -> set[int]:
    with self._lock:
      return set(self._jobs_by_pid.keys())

  def detect_foreign_solver_pids(
      self, exec_host: hosts.ExecutionHost
  ) -> list[dict[str, Any]]:
    """Returns non-agent ADS solver/GUI processes active on `exec_host`."""
    owned = self.owned_pids()
    solver_names = {s.lower() for s in hosts.SOLVER_EXECUTABLE_FAMILIES}
    foreign: list[dict[str, Any]] = []
    for proc in exec_host.list_processes():
      pid = int(proc.get("pid", 0))
      name = str(proc.get("name", "")).strip()
      if pid <= 0 or pid in owned:
        continue
      if name.lower() in solver_names:
        foreign.append({"pid": pid, "name": name})
    return foreign

  def wait_for_solver_slot(
      self,
      exec_host: hosts.ExecutionHost,
      *,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      poll_interval: float = 0.25,
  ) -> list[int]:
    """Queues behind foreign ADS processes up to `queue_timeout` seconds."""
    foreign = self.detect_foreign_solver_pids(exec_host)
    if not foreign or allow_concurrent:
      return [int(p["pid"]) for p in foreign]

    seen_pids = [int(p["pid"]) for p in foreign]
    deadline = time.monotonic() + max(0.0, float(queue_timeout))
    while time.monotonic() < deadline:
      time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))
      foreign = self.detect_foreign_solver_pids(exec_host)
      if not foreign:
        return seen_pids

    active_desc = ", ".join(f"{p['name']}(pid={p['pid']})" for p in foreign[:5])
    raise JobStoreError(
        "SOLVER_BUSY_TIMEOUT",
        "Non-agent Keysight ADS processes remain active after"
        f" {queue_timeout:.1f}s ({active_desc}); refusing to collide or"
        " terminate foreign processes. Pass `allow_concurrent=True` if"
        " concurrent seats are available.",
    )

  def create_and_spawn_job(
      self,
      *,
      exec_host: hosts.ExecutionHost,
      spec: app_registry.AppSpec,
      argv: Sequence[str],
      install_root: str,
      mode: str = "headless",
      language: str = "cli",
      target: str = "auto",
      host_alias: str = "",
      staged_files: dict[str, bytes] | None = None,
      extra_env: dict[str, str] | None = None,
      queued_behind_pids: Sequence[int] = (),
  ) -> JobRecord:
    """Creates a tokenized workdir, stages files, spawns `argv`, and records PID."""
    preflight = exec_host.check_license_tcp_preflight()
    if not preflight.ok:
      raise hosts.HostError(
          preflight.error_code,
          preflight.error_message,
          details=preflight.to_error_details(),
      )
    job_id = f"ads_job_{uuid.uuid4().hex[:12]}"
    token = uuid.uuid4().hex
    work_dir = exec_host.create_work_dir(job_id)

    token_doc = json.dumps({
        "job_id": job_id,
        "token": token,
        "app_key": spec.key,
        "created_at": time.time(),
    })
    exec_host.write_text(
        exec_host.join_path(work_dir, TOKEN_FILENAME), token_doc
    )

    if staged_files:
      for rel_name, content in staged_files.items():
        dest = exec_host.join_path(work_dir, rel_name)
        exec_host.write_bytes(dest, content)

    spawned = exec_host.spawn_process(
        argv,
        work_dir=work_dir,
        install_root=install_root,
        mode=mode,
        extra_env=extra_env,
    )
    now = time.time()
    rec = JobRecord(
        job_id=job_id,
        token=token,
        app_key=spec.key,
        app_name=spec.name,
        cli_family=spec.cli_family,
        mode=mode,
        language=language,
        target=target,
        host_alias=host_alias,
        install_root=install_root,
        work_dir=work_dir,
        command=tuple(argv),
        stdout_path=spawned.stdout_path,
        stderr_path=spawned.stderr_path,
        pid=spawned.pid,
        child_pid=spawned.child_pid,
        status="RUNNING",
        started_at=now,
        queued_behind_foreign_pids=tuple(int(x) for x in queued_behind_pids),
    )
    with self._lock:
      self._jobs[job_id] = rec
      if spawned.pid > 0:
        self._jobs_by_pid[spawned.pid] = rec
      if spawned.child_pid and spawned.child_pid > 0:
        self._jobs_by_pid[spawned.child_pid] = rec
      self._persist_locked()
    return rec

  def register_child_pid(
      self, job_id_or_pid: str | int, child_pid: int
  ) -> None:
    """Records a discovered GUI/solver descendant PID onto an owned job."""
    if child_pid <= 0:
      return
    with self._lock:
      rec: JobRecord | None
      if isinstance(job_id_or_pid, int):
        rec = self._jobs_by_pid.get(job_id_or_pid)
      else:
        rec = self._jobs.get(str(job_id_or_pid))
      if rec is None:
        return
      rec.child_pid = int(child_pid)
      self._jobs_by_pid[int(child_pid)] = rec
      self._persist_locked()

  @staticmethod
  def _normalize_exit_code(rec: JobRecord, raw_code: int) -> int:
    if (
        rec.cli_family == "help_launcher" or rec.app_key == "ads_manuals"
    ) and raw_code in (0, -1, 1, 4294967295):
      return 0
    return raw_code

  def refresh_job(self, job_id: str) -> JobRecord:
    """Refreshes running/completed status for `job_id` from its execution host."""
    with self._lock:
      self._load_persisted_jobs()
      rec = self._jobs.get(job_id)
      if rec is None:
        raise JobStoreError(
            "UNKNOWN_JOB_ID",
            f"Unknown job_id {job_id!r}. Call `list_jobs` to inspect tracked"
            " jobs.",
        )
      if rec.status in TERMINAL_STATUSES:
        return rec
      if rec.seeded_from_store and not rec.work_dir:
        return rec

    exec_host = self._router.select(rec.target, rec.host_alias)
    rc_path = (
        exec_host.join_path(rec.work_dir, EXIT_CODE_FILENAME)
        if rec.work_dir
        else ""
    )
    has_rc, raw_rc = (
        _read_exit_code_file(exec_host, rc_path) if rc_path else (False, None)
    )
    if not has_rc:
      if rec.pid is None or rec.seeded_from_store:
        return rec
      root_alive = exec_host.is_pid_running(rec.pid)
      child_alive = (
          rec.child_pid is not None
          and rec.child_pid > 0
          and exec_host.is_pid_running(rec.child_pid)
      )
      if root_alive or child_alive:
        return rec
      # Windows GUI launcher stubs (`ads.exe`, `linecalc.exe`, `smg.exe`,
      # `dds.exe`) may exit within a few seconds while `hpeesofemx.exe` spawns
      # the real GUI binary; keep GUI sessions RUNNING during that handoff.
      if (
          rec.mode.strip().lower() in ("gui", "gui_session1")
          and not exec_host.is_fake
          and rec.started_at is not None
          and (time.time() - rec.started_at) < 25.0
      ):
        return rec
      if rc_path:
        has_rc, raw_rc = _read_exit_code_file(exec_host, rc_path)

    with self._lock:
      if has_rc and raw_rc is not None:
        norm_code = self._normalize_exit_code(rec, raw_rc)
        rec.returncode = norm_code
        rec.status = "SUCCEEDED" if norm_code == 0 else "FAILED"
      elif not has_rc and rec.mode.strip().lower() in ("gui", "gui_session1"):
        rec.returncode = None
        rec.status = "COMPLETED"
      else:
        rec.returncode = None
        rec.status = "FAILED"
      rec.finished_at = rec.finished_at or time.time()
      self._persist_locked()
      return rec

  def wait_for_job(
      self, job_id: str, *, timeout_sec: float = 60.0
  ) -> JobRecord:
    """Polls `refresh_job` until `job_id` reaches a terminal status or times out."""
    deadline = time.monotonic() + max(0.05, float(timeout_sec))
    rec = self.refresh_job(job_id)
    exec_host = self._router.select(rec.target, rec.host_alias)
    poll_sec = 0.08 if exec_host.is_fake else 0.75
    while rec.status not in TERMINAL_STATUSES and time.monotonic() < deadline:
      time.sleep(min(poll_sec, max(0.02, deadline - time.monotonic())))
      rec = self.refresh_job(job_id)
    return rec

  def list_jobs(
      self, *, status_filter: str = "", limit: int = 50
  ) -> list[dict[str, Any]]:
    with self._lock:
      self._load_persisted_jobs()
      ids = list(self._jobs.keys())
    for jid in ids:
      try:
        self.refresh_job(jid)
      except (JobStoreError, hosts.HostError):
        pass
    norm_status = status_filter.strip().upper()
    with self._lock:
      records = sorted(
          self._jobs.values(), key=lambda r: r.created_at, reverse=True
      )
      if norm_status:
        if norm_status in ("SUCCEEDED", "COMPLETED"):
          records = [
              r for r in records if r.status in ("SUCCEEDED", "COMPLETED")
          ]
        else:
          records = [r for r in records if r.status == norm_status]
      return [r.to_dict() for r in records[: max(1, int(limit))]]

  def _verify_workdir_token(
      self, exec_host: hosts.ExecutionHost, rec: JobRecord
  ) -> None:
    """Verifies `.ads_mcp_token` matches `rec.token` before destructive actions."""
    if not rec.work_dir:
      if rec.seeded_from_store:
        return
      raise JobStoreError(
          "MISSING_WORKDIR_TOKEN",
          f"Job {rec.job_id!r} has no workdir to verify ownership.",
      )
    tok_path = exec_host.join_path(rec.work_dir, TOKEN_FILENAME)
    local_tok = pathlib.Path(rec.work_dir) / TOKEN_FILENAME
    raw_tok: str | None = None
    if local_tok.is_file():
      raw_tok = local_tok.read_text(encoding="utf-8", errors="replace")
    elif exec_host.path_exists(tok_path):
      raw_tok = exec_host.read_text(tok_path, max_bytes=4096)

    if raw_tok is None:
      if rec.seeded_from_store and not rec.token:
        return
      raise JobStoreError(
          "MISSING_WORKDIR_TOKEN",
          f"Ownership token `{TOKEN_FILENAME}` is missing in {rec.work_dir!r};"
          " refusing to terminate process.",
      )
    try:
      parsed = json.loads(raw_tok)
      disk_token = str(parsed.get("token") or "")
    except ValueError:
      disk_token = raw_tok.strip()
    if rec.token and disk_token != rec.token:
      raise JobStoreError(
          "TOKEN_MISMATCH",
          f"Ownership token mismatch for job {rec.job_id!r}; refusing to"
          " terminate process.",
      )

  def get_job_result_payload(
      self, job_id: str, *, tail_lines: int = 80
  ) -> dict[str, Any]:
    """Builds the structured result payload for `get_job_result`."""
    rec = self.refresh_job(job_id)
    exec_host = self._router.select(rec.target, rec.host_alias)

    stdout_txt = ""
    stderr_txt = ""
    for attr_path, is_out in (
        (rec.stdout_path, True),
        (rec.stderr_path, False),
    ):
      if not attr_path:
        continue
      try:
        txt = exec_host.read_text(attr_path, max_bytes=512 * 1024)
        if is_out:
          stdout_txt = txt
        else:
          stderr_txt = txt
      except hosts.HostError:
        pass

    n_tail = max(1, int(tail_lines))
    out_lines = stdout_txt.splitlines()[-n_tail:]
    err_lines = stderr_txt.splitlines()[-n_tail:]

    artifacts = exec_host.list_files(rec.work_dir) if rec.work_dir else []
    if not artifacts and rec.seeded_files:
      for fp in rec.seeded_files:
        p = pathlib.Path(fp)
        artifacts.append({
            "name": p.name,
            "rel_path": p.name,
            "path": str(p),
            "size_bytes": p.stat().st_size if p.is_file() else 0,
        })

    diagnosis = parsers.diagnose_batch_execution(
        rec.returncode,
        stdout_txt,
        stderr_txt,
        cli_family=rec.cli_family,
        status=rec.status,
    )
    return {
        "job": rec.to_dict(),
        "status": rec.status,
        "returncode": rec.returncode,
        "stdout_tail": "\n".join(out_lines),
        "stderr_tail": "\n".join(err_lines),
        "artifacts": artifacts,
        "diagnosis": diagnosis.to_dict(),
    }

  def cancel_job(self, job_id: str) -> dict[str, Any]:
    """Cancels a server-owned job after verifying its `.ads_mcp_token`."""
    rec = self.refresh_job(job_id)
    if rec.status in TERMINAL_STATUSES:
      return {
          "job_id": rec.job_id,
          "status": rec.status,
          "cancelled": False,
          "already_terminal": True,
          "pid": rec.pid,
      }
    exec_host = self._router.select(rec.target, rec.host_alias)
    self._verify_workdir_token(exec_host, rec)
    killed = False
    if rec.pid is not None and rec.pid > 0:
      killed = exec_host.terminate_pid(rec.pid, child_pid=rec.child_pid)
      if rec.app_key == "ads_main":
        exec_host.cleanup_rpyc_session_files(
            [p for p in (rec.pid, rec.child_pid) if p]
        )
    with self._lock:
      rec.status = "CANCELLED"
      rec.finished_at = time.time()
      self._persist_locked()
    return {
        "job_id": rec.job_id,
        "status": rec.status,
        "cancelled": True,
        "terminated_process": killed,
        "pid": rec.pid,
    }

  def fetch_job_files(
      self,
      job_id: str,
      *,
      output_dir: str = "",
      patterns: Sequence[str] = (),
  ) -> dict[str, Any]:
    """Copies job output files from the target host into a local directory."""
    rec = self.refresh_job(job_id)
    exec_host = self._router.select(rec.target, rec.host_alias)

    if output_dir and output_dir.strip():
      dest_root = pathlib.Path(output_dir.strip())
      dest_root.mkdir(parents=True, exist_ok=True)
    else:
      dest_root = pathlib.Path(
          tempfile.mkdtemp(prefix=f"ads_fetched_{rec.job_id}_")
      )

    remote_files = exec_host.list_files(rec.work_dir) if rec.work_dir else []
    seen_paths = {str(f["path"]) for f in remote_files}
    for sf in rec.seeded_files:
      if sf not in seen_paths:
        p = pathlib.Path(sf)
        remote_files.append({
            "name": p.name,
            "rel_path": p.name,
            "path": sf,
            "size_bytes": p.stat().st_size if p.is_file() else 0,
        })

    fetched: list[dict[str, Any]] = []
    for item in remote_files:
      rel = str(item.get("rel_path") or item["name"])
      if patterns:
        if not any(
            pathlib.PurePath(rel).match(pat)
            or pathlib.PurePath(item["name"]).match(pat)
            for pat in patterns
        ):
          continue
      # Block path traversal in remote relative paths.
      safe_rel = pathlib.Path(rel.replace("\\", "/"))
      if ".." in safe_rel.parts or safe_rel.is_absolute():
        safe_rel = pathlib.Path(item["name"])
      local_dest = dest_root / safe_rel
      src_path = str(item["path"])
      if pathlib.Path(src_path).resolve() == local_dest.resolve():
        fetched.append({
            "name": item["name"],
            "local_path": str(local_dest),
            "size_bytes": local_dest.stat().st_size,
        })
        continue
      raw = exec_host.read_bytes(src_path)
      local_dest.parent.mkdir(parents=True, exist_ok=True)
      local_dest.write_bytes(raw)
      fetched.append({
          "name": item["name"],
          "local_path": str(local_dest),
          "size_bytes": len(raw),
      })

    return {
        "job_id": rec.job_id,
        "output_dir": str(dest_root),
        "fetched_count": len(fetched),
        "files": fetched,
    }

  def get_owned_record_for_pid(self, pid: int) -> JobRecord:
    """Returns the server-owned `JobRecord` for `pid`, or raises `JobStoreError`."""
    if pid <= 0:
      raise JobStoreError(
          "INVALID_PID",
          f"PID must be a positive server-owned integer (got {pid}).",
      )
    with self._lock:
      self._load_persisted_jobs()
      rec = self._jobs_by_pid.get(int(pid))
    if rec is None:
      raise JobStoreError(
          "UNTRACKED_OR_INVALID_PID",
          f"PID {pid} is not owned by this `ads-simulation` server; refusing to"
          " inspect or terminate non-agent processes.",
      )
    return rec

  def close_owned_app(
      self,
      pid: int,
      *,
      expected_spec: app_registry.AppSpec | None = None,
  ) -> dict[str, Any]:
    """Closes a server-owned GUI/batch PID after verifying `.ads_mcp_token`."""
    rec = self.get_owned_record_for_pid(pid)
    exec_host = self._router.select(rec.target, rec.host_alias)
    self._verify_workdir_token(exec_host, rec)

    warnings: list[str] = []
    if expected_spec is not None and expected_spec.key != rec.app_key:
      warnings.append(
          f"PID {pid} was registered under {rec.app_key!r} (requested"
          f" {expected_spec.key!r}); verified server ownership token before"
          " closing."
      )

    terminated = exec_host.terminate_pid(
        rec.pid or pid, child_pid=rec.child_pid
    )
    cleaned_sessions: list[str] = []
    if rec.app_key == "ads_main" or (
        expected_spec is not None and expected_spec.key == "ads_main"
    ):
      cleaned_sessions = exec_host.cleanup_rpyc_session_files(
          [p for p in (rec.pid, rec.child_pid, pid) if p]
      )
    with self._lock:
      if rec.status not in TERMINAL_STATUSES:
        rec.status = "CANCELLED"
        rec.finished_at = time.time()
      self._persist_locked()

    return {
        "pid": pid,
        "job_id": rec.job_id,
        "app_key": rec.app_key,
        "terminated": terminated,
        "cleaned_rpyc_sessions": cleaned_sessions,
        "warnings": warnings,
    }
