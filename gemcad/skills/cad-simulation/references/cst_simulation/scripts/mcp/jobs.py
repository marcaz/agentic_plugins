r"""Asynchronous tokenized job manager and solver preflight (`jobs.py`).

Enforces safe CST Studio Suite process lifecycle management:
1. Isolated per-job workdir (`<work_root>\<job_id>`) stamped
   with `.cst_mcp_token`.
2. Solver collision preflight across `CST DESIGN ENVIRONMENT_AMD64.exe`,
   `Solver_*.exe`, `idemmp_*.exe`, and `operafea_solver.exe`.
3. Exit-code normalization supporting IdEM's `rc in (0, 1)` normal completion
   convention alongside output-file verification.
4. Strict own-PID-only `cancel_job` / `close_owned_app` termination that refuses
   negative/0 PIDs, untracked foreign user PIDs, tampered `.cst_mcp_token`
   files, and `attach=True` read-only sessions.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import datetime
import json
import ntpath
import os
import pathlib
import re
import tempfile
import time
from typing import Any
import uuid

if __package__:
  from . import app_registry  # pylint: disable=g-import-not-at-top
  from . import hosts  # pylint: disable=g-import-not-at-top
  from . import parsers  # pylint: disable=g-import-not-at-top
else:
  import app_registry  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import hosts  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

TOKEN_FILENAME = ".cst_mcp_token"
EXIT_CODE_FILENAME = ".cst_exit_code"

VALID_JOB_STATUSES = frozenset({
    "QUEUED",
    "RUNNING",
    "COMPLETED",
    "SUCCEEDED",
    "FAILED",
    "CANCELLED",
})

SOLVER_PROCESS_NAMES = frozenset({
    "solver_hf_amd64.exe",
    "solver_hf_td_amd64.exe",
    "solver_hf_hex_fd_amd64.exe",
    "solver_hf_tet_fd_amd64.exe",
    "solver_hf_int_fd_amd64.exe",
    "solver_hf_asymptotic_amd64.exe",
    "solver_circuit_amd64.exe",
    "solver_partialrlc_amd64.exe",
    "solver_td_amd64.exe",
    "solver_fd_amd64.exe",
    "solver_em_amd64.exe",
    "solver_ie_amd64.exe",
    "idemmp_dc.exe",
    "idemmp_fitting.exe",
    "idemmp_passivity.exe",
    "idemmp_export.exe",
    "idemmp_causality.exe",
    "idemmp_checkaccuracy.exe",
    "operafea_solver.exe",
})

_DE_PROCESS_NAMES = frozenset({
    "cst design environment_amd64.exe",
    "cst design environment_amd64",
})

_BATCH_DE_CLI_RE = re.compile(
    r"(?:^|\s)(?:--hide|-[mrfetiapocqb])(?:\s|$)", re.IGNORECASE
)


def _is_active_solver_process(proc: Mapping[str, Any]) -> bool:
  """Returns True only for active CST/IdEM solver binaries or batch DE jobs."""
  pname = ntpath.basename(str(proc.get("name") or "")).strip().lower()
  if not pname:
    return False
  stem = pname[:-4] if pname.endswith(".exe") else pname
  if (
      pname in SOLVER_PROCESS_NAMES
      or stem.startswith("solver_")
      or stem.startswith("idemmp_")
      or stem == "operafea_solver"
  ):
    return True
  if pname in _DE_PROCESS_NAMES:
    cmdline = str(proc.get("command_line") or "")
    if _BATCH_DE_CLI_RE.search(cmdline) is not None:
      return True
    try:
      cpu_pct = float(proc.get("cpu_percent") or 0.0)
    except (TypeError, ValueError):
      cpu_pct = 0.0
    if bool(proc.get("cpu_active")) or cpu_pct >= 50.0:
      return True
  return False


def _utc_now_iso() -> str:
  return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _read_exit_code_file(
    exec_host: hosts.ExecutionHost, rc_path: str
) -> tuple[bool, int | None]:
  """Reads `.cst_exit_code`, returning `(exists, returncode)`."""
  if not exec_host.path_exists(rc_path):
    return False, None
  try:
    raw_rc = exec_host.read_text(rc_path, max_bytes=64).strip()
    return True, int(raw_rc.splitlines()[0].strip())
  except (hosts.HostError, ValueError, IndexError):
    return True, None


class JobStoreError(RuntimeError):
  """Structured job lifecycle or ownership error."""

  def __init__(
      self, code: str, message: str, *, suggestion: str | None = None
  ) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.suggestion = suggestion


@dataclasses.dataclass
class JobRecord:
  """Persistent metadata for a single CST MCP job or launched app."""

  job_id: str
  token: str
  app_key: str
  app_name: str
  mode: str
  language: str
  target: str
  host_alias: str
  os_family: str
  install_root: str
  work_dir: str
  command: list[str]
  status: str
  created_at: str
  updated_at: str
  pid: int | None = None
  child_pid: int | None = None
  returncode: int | None = None
  acceptable_returncodes: list[int] = dataclasses.field(
      default_factory=lambda: [0]
  )
  owned_by_server: bool = True
  attached_readonly: bool = False
  stdout_path: str = ""
  stderr_path: str = ""
  project_path: str | None = None
  sha256_before: str | None = None
  sha256_after: str | None = None
  seeded_files: list[str] = dataclasses.field(default_factory=list)
  seeded_from_store: bool = False
  notes: list[str] = dataclasses.field(default_factory=list)

  def to_dict(self) -> dict[str, Any]:
    """Serializes the job record for MCP tool responses."""
    out: dict[str, Any] = {
        "job_id": self.job_id,
        "app": self.app_key,
        "app_key": self.app_key,
        "app_name": self.app_name,
        "mode": self.mode,
        "language": self.language,
        "target": self.target,
        "host": self.host_alias or "local",
        "os_family": self.os_family,
        "install_root": self.install_root,
        "work_dir": self.work_dir,
        "workdir": self.work_dir,
        "command": list(self.command),
        "status": self.status,
        "pid": self.pid,
        "child_pid": self.child_pid,
        "returncode": self.returncode,
        "rc": self.returncode,
        "acceptable_returncodes": list(self.acceptable_returncodes),
        "owned_by_server": self.owned_by_server,
        "attached_readonly": self.attached_readonly,
        "created_at": self.created_at,
        "updated_at": self.updated_at,
        "files": list(self.seeded_files),
        "notes": list(self.notes),
    }
    if self.project_path is not None:
      out["project_path"] = self.project_path
      out["sha256_before"] = self.sha256_before
      out["sha256_after"] = self.sha256_after
      if self.sha256_before is not None and self.sha256_after is not None:
        out["sha256_unchanged"] = self.sha256_before == self.sha256_after
    return out

  @classmethod
  def from_dict(
      cls, raw: Mapping[str, Any], *, seeded_from_store: bool = False
  ) -> JobRecord:
    """Rehydrates a `JobRecord` from persisted or harness-seeded JSON."""
    app_val = str(
        raw.get("app_key") or raw.get("app") or "cst_studio_suite"
    ).strip()
    wd = str(raw.get("work_dir") or raw.get("workdir") or "")
    rc_raw = raw.get("returncode", raw.get("rc"))
    rc = int(rc_raw) if isinstance(rc_raw, int) else None
    pid_raw = raw.get("pid")
    pid = int(pid_raw) if isinstance(pid_raw, int) else None
    child_raw = raw.get("child_pid")
    child_pid = int(child_raw) if isinstance(child_raw, int) else None
    files_raw = raw.get("files") or raw.get("seeded_files") or ()
    now = _utc_now_iso()
    return cls(
        job_id=str(raw["job_id"]),
        token=str(raw.get("token") or ""),
        app_key=app_val,
        app_name=str(raw.get("app_name") or app_val),
        mode=str(raw.get("mode") or "headless"),
        language=str(raw.get("language") or "cli"),
        target=str(raw.get("target") or "auto"),
        host_alias=str(raw.get("host_alias") or raw.get("host") or ""),
        os_family=str(raw.get("os_family") or "windows"),
        install_root=str(raw.get("install_root") or ""),
        work_dir=wd,
        command=[str(x) for x in raw.get("command", ())],
        status=str(raw.get("status") or "RUNNING").upper(),
        created_at=str(raw.get("created_at") or now),
        updated_at=str(raw.get("updated_at") or now),
        pid=pid,
        child_pid=child_pid,
        returncode=rc,
        acceptable_returncodes=[
            int(x) for x in raw.get("acceptable_returncodes", [0])
        ],
        owned_by_server=bool(raw.get("owned_by_server", True)),
        attached_readonly=bool(raw.get("attached_readonly", False)),
        stdout_path=str(
            raw.get("stdout_path")
            or (str(pathlib.Path(wd) / "stdout.log") if wd else "")
        ),
        stderr_path=str(
            raw.get("stderr_path")
            or (str(pathlib.Path(wd) / "stderr.log") if wd else "")
        ),
        project_path=(
            str(raw["project_path"])
            if raw.get("project_path") is not None
            else None
        ),
        sha256_before=(
            str(raw["sha256_before"])
            if raw.get("sha256_before") is not None
            else None
        ),
        sha256_after=(
            str(raw["sha256_after"])
            if raw.get("sha256_after") is not None
            else None
        ),
        seeded_files=[str(x) for x in files_raw],
        seeded_from_store=bool(
            raw.get("seeded_from_store", False) or seeded_from_store
        ),
        notes=[str(x) for x in raw.get("notes", ())],
    )


class JobStore:
  """Tracks MCP-spawned CST jobs and enforces strict `.cst_mcp_token` ownership."""

  def __init__(
      self,
      router: hosts.HostRouter,
      *,
      store_dir: pathlib.Path | None = None,
  ) -> None:
    self._router = router
    if store_dir is not None:
      self._store_dir = store_dir
    else:
      env_dir = (
          os.environ.get("CST_MCP_JOB_STORE_DIR", "").strip()
          or os.environ.get("CST_MCP_STATE_DIR", "").strip()
          or os.environ.get("CST_JOB_STORE_DIR", "").strip()
      )
      if env_dir:
        self._store_dir = pathlib.Path(env_dir)
      else:
        self._store_dir = (
            pathlib.Path(tempfile.gettempdir()) / f"cst_mcp_store_{os.getpid()}"
        )
    self._store_dir.mkdir(parents=True, exist_ok=True)
    self._jobs: dict[str, JobRecord] = {}
    self._pid_to_job_id: dict[int, str] = {}
    self._load_persisted_jobs()

  def _state_file(self) -> pathlib.Path:
    return self._store_dir / "jobs.json"

  def _index_loaded_record(self, rec: JobRecord) -> None:
    if rec.job_id in self._jobs:
      return
    self._jobs[rec.job_id] = rec
    if rec.owned_by_server:
      if rec.pid is not None and rec.pid > 0:
        self._pid_to_job_id[rec.pid] = rec.job_id
      if rec.child_pid is not None and rec.child_pid > 0:
        self._pid_to_job_id[rec.child_pid] = rec.job_id

  def _load_persisted_jobs(self) -> None:
    """Loads persisted or seeded job JSON records from `_store_dir`."""
    if not self._store_dir.is_dir():
      return
    for candidate_name in ("jobs.json", "jobs_index.json"):
      sf = self._store_dir / candidate_name
      if not sf.is_file():
        continue
      try:
        doc = json.loads(sf.read_text(encoding="utf-8"))
      except (OSError, ValueError):
        continue
      entries: list[Mapping[str, Any]] = []
      if isinstance(doc, Mapping):
        jobs_val = doc.get("jobs", ())
        if isinstance(jobs_val, Mapping):
          entries = [v for v in jobs_val.values() if isinstance(v, Mapping)]
        elif isinstance(jobs_val, Sequence):
          entries = [v for v in jobs_val if isinstance(v, Mapping)]
        elif "job_id" in doc:
          entries = [doc]
      elif isinstance(doc, list):
        entries = [v for v in doc if isinstance(v, Mapping)]

      for item in entries:
        if "job_id" not in item:
          continue
        try:
          self._index_loaded_record(
              JobRecord.from_dict(item, seeded_from_store=True)
          )
        except (KeyError, TypeError, ValueError):
          continue

    for jf in sorted(self._store_dir.glob("*.json")):
      if jf.name in ("jobs.json", "jobs_index.json"):
        continue
      try:
        raw = json.loads(jf.read_text(encoding="utf-8"))
      except (OSError, ValueError):
        continue
      if isinstance(raw, Mapping) and "job_id" in raw:
        try:
          self._index_loaded_record(
              JobRecord.from_dict(raw, seeded_from_store=True)
          )
        except (KeyError, TypeError, ValueError):
          continue

  def _persist(self) -> None:
    self._store_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": _utc_now_iso(),
        "jobs": {jid: r.to_dict() for jid, r in self._jobs.items()},
    }
    tmp = self._state_file().with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(self._state_file())

  def detect_foreign_solver_pids(
      self, exec_host: hosts.ExecutionHost
  ) -> list[int]:
    """Lists active CST/IdEM solver PIDs NOT owned by this `JobStore`."""
    owned_pids = {
        pid
        for pid, jid in self._pid_to_job_id.items()
        if jid in self._jobs and self._jobs[jid].owned_by_server
    }
    foreign: list[int] = []
    for proc in exec_host.list_processes():
      pid = int(proc.get("pid") or 0)
      if pid > 0 and pid not in owned_pids and _is_active_solver_process(proc):
        foreign.append(pid)
    return sorted(set(foreign))

  def wait_for_solver_slot(
      self,
      exec_host: hosts.ExecutionHost,
      *,
      allow_concurrent: bool = False,
      queue_timeout: float = 0.0,
      poll_interval: float = 0.25,
  ) -> list[int]:
    """Queues behind active CST solver processes unless `allow_concurrent=True`."""
    deadline = time.monotonic() + max(0.0, queue_timeout)
    while True:
      foreign = self.detect_foreign_solver_pids(exec_host)
      active_owned = [
          r.pid
          for r in self._jobs.values()
          if r.status == "RUNNING"
          and r.mode == "headless"
          and r.owned_by_server
          and r.pid is not None
          and exec_host.is_pid_running(r.pid)
      ]
      busy = foreign + [int(p) for p in active_owned if p is not None]
      if not busy or allow_concurrent:
        return busy
      if time.monotonic() >= deadline:
        raise JobStoreError(
            "SOLVER_BUSY_TIMEOUT",
            f"Active CST solver process(es) {busy} are still running after"
            f" {queue_timeout:.1f}s preflight wait.",
            suggestion=(
                "Wait for the existing CST simulation to finish, increase"
                " `queue_timeout`, or pass `allow_concurrent=True` if multiple"
                " solver seats are available."
            ),
        )
      time.sleep(min(poll_interval, max(0.02, deadline - time.monotonic())))

  def allocate_job_workdir(
      self, exec_host: hosts.ExecutionHost, app_key: str
  ) -> tuple[str, str, str]:
    """Creates `<work_root>/<job_id>` and writes `.cst_mcp_token`."""
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y%m%d_%H%M%S"
    )
    short = uuid.uuid4().hex[:8]
    safe_key = "".join(c if c.isalnum() or c == "_" else "_" for c in app_key)
    job_id = f"cst_{safe_key}_{stamp}_{short}"
    token = uuid.uuid4().hex
    work_dir = exec_host.create_work_dir(job_id)
    token_path = exec_host.join_path(work_dir, TOKEN_FILENAME)
    token_doc = {
        "job_id": job_id,
        "token": token,
        "app_key": app_key,
        "created_at": _utc_now_iso(),
    }
    exec_host.write_text(token_path, json.dumps(token_doc, indent=2))
    return job_id, token, work_dir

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
      preallocated: tuple[str, str, str] | None = None,
      cwd: str = "",
      extra_env: Mapping[str, str] | None = None,
      owned_by_server: bool = True,
      attached_readonly: bool = False,
      project_path: str | None = None,
      sha256_before: str | None = None,
      notes: Sequence[str] = (),
  ) -> JobRecord:
    """Spawns a CST process on `exec_host` and persists its `JobRecord`."""
    if not attached_readonly:
      preflight = exec_host.check_license_tcp_preflight()
      if not preflight.ok:
        raise hosts.HostError(
            preflight.error_code,
            preflight.error_message,
            suggestion=preflight.remediation,
            details=preflight.to_error_details(),
        )
    if preallocated is not None:
      job_id, token, work_dir = preallocated
    else:
      job_id, token, work_dir = self.allocate_job_workdir(exec_host, spec.key)

    merged_env = dict(spec.extra_env)
    if extra_env:
      merged_env.update(extra_env)
    effective_cwd = cwd or spec.resolve_cwd(install_root, fallback_cwd=work_dir)

    spawned = exec_host.spawn_process(
        argv,
        work_dir=work_dir,
        install_root=install_root,
        mode="gui" if mode in ("gui", "gui_session1") else "headless",
        cwd=effective_cwd,
        extra_env=merged_env,
    )
    now = _utc_now_iso()
    rec = JobRecord(
        job_id=job_id,
        token=token,
        app_key=spec.key,
        app_name=spec.name,
        mode="gui" if mode in ("gui", "gui_session1") else "headless",
        language=language,
        target=target,
        host_alias=host_alias,
        os_family=exec_host.os_family,
        install_root=install_root,
        work_dir=work_dir,
        command=[str(x) for x in argv],
        status="RUNNING",
        created_at=now,
        updated_at=now,
        pid=spawned.pid,
        child_pid=spawned.child_pid,
        acceptable_returncodes=list(spec.acceptable_returncodes or (0,)),
        owned_by_server=owned_by_server,
        attached_readonly=attached_readonly,
        stdout_path=spawned.stdout_path,
        stderr_path=spawned.stderr_path,
        project_path=project_path,
        sha256_before=sha256_before,
        notes=list(notes),
    )
    self._refresh_record(rec, exec_host)
    self._jobs[job_id] = rec
    if rec.pid is not None and rec.owned_by_server:
      self._pid_to_job_id[rec.pid] = job_id
    self._persist()
    return rec

  def _host_for_record(self, rec: JobRecord) -> hosts.ExecutionHost:
    return self._router.select(target=rec.target, host=rec.host_alias)

  def _refresh_record(
      self, rec: JobRecord, exec_host: hosts.ExecutionHost | None = None
  ) -> JobRecord:
    """Updates `rec.status` and `rec.returncode` from exit-code markers/PIDs."""
    if rec.status in ("COMPLETED", "SUCCEEDED", "FAILED", "CANCELLED"):
      return rec
    if rec.seeded_from_store and not rec.work_dir:
      return rec
    h = exec_host or self._host_for_record(rec)
    rc_path = h.join_path(rec.work_dir, EXIT_CODE_FILENAME)
    has_rc, rc = _read_exit_code_file(h, rc_path)
    if not has_rc:
      if rec.pid is None or rec.seeded_from_store or h.is_pid_running(rec.pid):
        return rec
      has_rc, rc = _read_exit_code_file(h, rc_path)

    rec.returncode = rc
    if has_rc and rc is not None:
      allowed = set(rec.acceptable_returncodes or [0])
      rec.status = "COMPLETED" if rc in allowed else "FAILED"
    elif not has_rc and rec.mode.strip().lower() in ("gui", "gui_session1"):
      rec.status = "COMPLETED"
    else:
      rec.status = "FAILED"
    if rec.project_path and h.path_exists(rec.project_path):
      try:
        rec.sha256_after = h.file_sha256(rec.project_path)
      except hosts.HostError:
        pass
    rec.updated_at = _utc_now_iso()
    return rec

  def get_job(self, job_id: str) -> JobRecord:
    """Looks up and refreshes a tracked `JobRecord` by `job_id`."""
    self._load_persisted_jobs()
    rec = self._jobs.get(job_id)
    if rec is None:
      raise JobStoreError(
          "UNKNOWN_JOB",
          f"Unknown job_id {job_id!r}.",
          suggestion="Call `list_jobs` to inspect tracked CST jobs.",
      )
    self._refresh_record(rec)
    self._persist()
    return rec

  def list_jobs(
      self, *, status: str | None = None, limit: int = 25
  ) -> list[JobRecord]:
    """Returns tracked jobs sorted newest-first, optionally filtered."""
    self._load_persisted_jobs()
    filt_status: str | None = None
    if status is not None and status.strip():
      cand = status.strip().upper()
      if cand not in VALID_JOB_STATUSES:
        raise JobStoreError(
            "INVALID_JOB_STATUS",
            f"Unknown status {status!r}; expected one of"
            f" {sorted(VALID_JOB_STATUSES)}.",
        )
      filt_status = cand

    lim = max(1, min(int(limit), 200))
    ordered = sorted(
        self._jobs.values(), key=lambda r: r.created_at, reverse=True
    )
    out: list[JobRecord] = []
    for rec in ordered:
      self._refresh_record(rec)
      if filt_status is not None:
        if filt_status in ("COMPLETED", "SUCCEEDED"):
          if rec.status not in ("COMPLETED", "SUCCEEDED"):
            continue
        elif rec.status != filt_status:
          continue
      out.append(rec)
      if len(out) >= lim:
        break
    self._persist()
    return out

  def get_job_result_payload(
      self, job_id: str, *, tail_bytes: int = 32768
  ) -> dict[str, Any]:
    """Returns stdout/stderr tails, artifact manifest, and batch diagnostics."""
    rec = self.get_job(job_id)
    h = self._host_for_record(rec)
    stdout_txt = ""
    stderr_txt = ""
    if rec.stdout_path and h.path_exists(rec.stdout_path):
      stdout_txt = h.read_text(rec.stdout_path, max_bytes=tail_bytes)
    if rec.stderr_path and h.path_exists(rec.stderr_path):
      stderr_txt = h.read_text(rec.stderr_path, max_bytes=tail_bytes)
    files = h.list_files(rec.work_dir) if rec.work_dir else []
    if not files and rec.seeded_files:
      for fp in rec.seeded_files:
        p = pathlib.Path(fp)
        files.append({
            "name": p.name,
            "rel_path": p.name,
            "path": str(p),
            "size_bytes": p.stat().st_size if p.is_file() else 0,
        })
    diagnosis = parsers.diagnose_batch_execution(
        rec.returncode,
        stdout_txt,
        stderr_txt,
        acceptable_returncodes=rec.acceptable_returncodes,
        has_artifacts=any(
            not f["name"].endswith(".log")
            and not f["name"].endswith(".bas")
            and not f["name"].endswith(".py")
            for f in files
        ),
        status=rec.status,
    )
    return {
        "job": rec.to_dict(),
        "status": rec.status,
        "returncode": rec.returncode,
        "stdout_tail": stdout_txt[-8192:],
        "stderr_tail": stderr_txt[-8192:],
        "artifacts": files,
        "diagnosis": diagnosis,
    }

  def _verify_workdir_token(
      self, rec: JobRecord, exec_host: hosts.ExecutionHost
  ) -> None:
    """Verifies `.cst_mcp_token` ownership before terminating a process."""
    if not rec.work_dir:
      if rec.seeded_from_store:
        return
      raise JobStoreError(
          "MISSING_OWNERSHIP_TOKEN",
          f"Refusing to terminate PID {rec.pid}: job {rec.job_id!r} has no"
          " work_dir.",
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
          "MISSING_OWNERSHIP_TOKEN",
          f"Refusing to terminate PID {rec.pid}: `{TOKEN_FILENAME}` missing in"
          f" {rec.work_dir!r}.",
      )
    try:
      doc = json.loads(raw_tok)
      disk_token = (
          str(doc.get("token") or "") if isinstance(doc, Mapping) else ""
      )
    except ValueError as exc:
      if rec.seeded_from_store and raw_tok.strip() == rec.token:
        return
      raise JobStoreError(
          "CORRUPT_OWNERSHIP_TOKEN",
          f"Refusing to terminate PID {rec.pid}: corrupt `{TOKEN_FILENAME}`.",
      ) from exc
    if rec.token and disk_token != rec.token:
      raise JobStoreError(
          "TOKEN_MISMATCH",
          f"Refusing to terminate PID {rec.pid}: ownership token mismatch.",
      )

  def cancel_job(self, job_id: str) -> JobRecord:
    """Terminates an MCP-owned job after verifying `.cst_mcp_token`."""
    rec = self.get_job(job_id)
    if rec.attached_readonly or not rec.owned_by_server:
      raise JobStoreError(
          "ATTACHED_SESSION_PROTECTED",
          f"Refusing to cancel job {job_id!r}: attached read-only CST sessions"
          " belong to the user and must never be terminated by the server.",
      )
    if rec.status in ("COMPLETED", "SUCCEEDED", "FAILED", "CANCELLED"):
      return rec
    h = self._host_for_record(rec)
    self._verify_workdir_token(rec, h)
    if rec.pid is not None and rec.pid > 0:
      h.terminate_pid(rec.pid, child_pid=rec.child_pid)
    rec.status = "CANCELLED"
    rec.updated_at = _utc_now_iso()
    self._persist()
    return rec

  def close_owned_app(
      self,
      pid: int,
      *,
      expected_spec: app_registry.AppSpec | None = None,
      attach: bool = False,
  ) -> dict[str, Any]:
    """Closes a server-launched CST PID; refuses attached or untracked PIDs."""
    if attach:
      raise JobStoreError(
          "ATTACHED_SESSION_PROTECTED",
          f"Refusing `close_app(pid={pid}, attach=True)`: attached CST"
          " sessions are strictly read-only and must never be closed by MCP.",
      )
    if pid <= 0:
      raise JobStoreError(
          "INVALID_PID",
          f"Invalid PID {pid}; PID must be a positive MCP-owned integer.",
      )
    self._load_persisted_jobs()
    job_id = self._pid_to_job_id.get(int(pid))
    if job_id is None or job_id not in self._jobs:
      raise JobStoreError(
          "UNTRACKED_PID",
          f"Refusing to terminate PID {pid}: process was not launched by this"
          " CST MCP server instance (user sessions are protected).",
      )
    rec = self._jobs[job_id]
    if rec.attached_readonly or not rec.owned_by_server:
      raise JobStoreError(
          "ATTACHED_SESSION_PROTECTED",
          f"Refusing to close PID {pid}: session is attached read-only.",
      )
    h = self._host_for_record(rec)
    self._verify_workdir_token(rec, h)
    warnings: list[str] = []
    if expected_spec is not None and rec.app_key not in (
        expected_spec.key,
        expected_spec.slug,
        expected_spec.name,
    ):
      warnings.append(
          f"PID {pid} was registered under {rec.app_key!r} (requested"
          f" {expected_spec.key!r}); verified server ownership token before"
          " closing."
      )
    terminated = h.terminate_pid(rec.pid or pid, child_pid=rec.child_pid)
    rec.status = "CANCELLED"
    rec.updated_at = _utc_now_iso()
    self._persist()
    return {
        "closed_pid": pid,
        "pid": pid,
        "child_pid": rec.child_pid,
        "job_id": rec.job_id,
        "app": rec.app_name,
        "app_key": rec.app_key,
        "terminated": terminated,
        "warnings": warnings,
    }

  def find_active_app_record(
      self, spec: app_registry.AppSpec
  ) -> JobRecord | None:
    """Finds the most recent running (or latest) job record for `spec`."""
    self._load_persisted_jobs()
    matching_keys = {spec.key, spec.slug, spec.name}
    for rec in sorted(
        self._jobs.values(), key=lambda r: r.created_at, reverse=True
    ):
      if rec.app_key in matching_keys and rec.pid is not None:
        self._refresh_record(rec)
        if rec.status == "RUNNING":
          return rec
    for rec in sorted(
        self._jobs.values(), key=lambda r: r.created_at, reverse=True
    ):
      if rec.app_key in matching_keys and rec.pid is not None:
        return rec
    return None

  def fetch_job_files(
      self,
      job_id: str,
      *,
      dest_dir: str | None = None,
      pattern: str = "*",
  ) -> dict[str, Any]:
    """Downloads job output files from `work_dir` into a local staging folder."""
    rec = self.get_job(job_id)
    h = self._host_for_record(rec)
    job_files = h.list_files(rec.work_dir) if rec.work_dir else []
    seen_paths = {str(f["path"]) for f in job_files}
    for sf in rec.seeded_files:
      if sf not in seen_paths:
        p = pathlib.Path(sf)
        job_files.append({
            "name": p.name,
            "rel_path": p.name,
            "path": sf,
            "size_bytes": p.stat().st_size if p.is_file() else 0,
        })
    if dest_dir and dest_dir.strip():
      local_base = pathlib.Path(dest_dir.strip())
    else:
      local_base = self._store_dir / "fetched" / rec.job_id
    local_base.mkdir(parents=True, exist_ok=True)

    fetched: list[dict[str, Any]] = []
    for fmeta in job_files:
      rel = str(fmeta["rel_path"]).replace("\\", "/")
      if not pathlib.PurePosixPath(rel).match(pattern) and not (
          pathlib.PurePosixPath(fmeta["name"]).match(pattern)
      ):
        continue
      safe_rel = pathlib.Path(rel)
      if ".." in safe_rel.parts or safe_rel.is_absolute():
        safe_rel = pathlib.Path(fmeta["name"])
      dest_p = (local_base / safe_rel).resolve()
      if not str(dest_p).startswith(str(local_base.resolve())):
        continue
      src_p = pathlib.Path(str(fmeta["path"]))
      if src_p.is_file() and src_p.resolve() == dest_p:
        fetched.append({
            "name": fmeta["name"],
            "rel_path": str(safe_rel),
            "local_path": str(dest_p),
            "size_bytes": dest_p.stat().st_size,
        })
        continue
      dest_p.parent.mkdir(parents=True, exist_ok=True)
      raw = (
          src_p.read_bytes() if src_p.is_file() else h.read_bytes(fmeta["path"])
      )
      dest_p.write_bytes(raw)
      fetched.append({
          "name": fmeta["name"],
          "rel_path": str(safe_rel),
          "local_path": str(dest_p),
          "size_bytes": len(raw),
      })

    return {
        "job_id": rec.job_id,
        "dest_dir": str(local_base),
        "output_dir": str(local_base),
        "count": len(fetched),
        "fetched_count": len(fetched),
        "files": fetched,
    }
