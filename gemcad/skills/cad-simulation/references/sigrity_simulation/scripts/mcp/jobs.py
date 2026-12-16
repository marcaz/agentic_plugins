r"""Async job manager, solver collision queue, and PID+token ownership enforcement.

Tracks every batch job and Session 1 GUI launch started by this MCP server in an
isolated per-job workdir (`<work_root>\\<job_id>\\`)
stamped
with `.sigrity_mcp_token`. Enforces two safety invariants:
  1. Preflight active-solver check: queues behind external Sigrity batch
     processes (up to `queue_timeout`) unless `allow_concurrent=True`.
  2. Strict ownership check: `cancel_job` and `close_app` only terminate
     numeric PIDs recorded by this server and verified against the job's token
     file — never killing processes by image name.
"""

from __future__ import annotations

from collections.abc import Sequence
import dataclasses
import fnmatch
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from typing import Any

_USED_PACKAGE_IMPORTS = False
try:
  import app_registry  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import hosts  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
except ImportError:
  if not _USED_PACKAGE_IMPORTS:
    raise

TOKEN_FILENAME = ".sigrity_mcp_token"
EXIT_CODE_FILENAME = ".sigrity_exit_code"
_INTERNAL_WORKDIR_FILES: frozenset[str] = frozenset({
    TOKEN_FILENAME,
    EXIT_CODE_FILENAME,
    ".sigrity_runner.py",
    ".sigrity_runner_cfg.json",
})


def _read_exit_code_file(
    host: hosts.ExecutionHost, rc_path: str
) -> tuple[bool, int | None]:
  """Reads `.sigrity_exit_code`, returning `(exists, rc)`."""
  if not host.file_exists(rc_path):
    return False, None
  try:
    raw_rc = host.read_text_file(rc_path, max_bytes=64).strip()
    return True, int(raw_rc.splitlines()[0].strip())
  except (hosts.HostError, ValueError, IndexError):
    return True, None


STATUS_ALIASES: dict[str, str] = {
    "queued": "QUEUED",
    "running": "RUNNING",
    "active": "RUNNING",
    "completed": "COMPLETED",
    "succeeded": "COMPLETED",
    "done": "COMPLETED",
    "failed": "FAILED",
    "error": "FAILED",
    "cancelled": "CANCELLED",
    "canceled": "CANCELLED",
    "closed": "CLOSED",
}


class JobError(Exception):
  """Structured error for job lookup, solver queuing, or PID ownership checks."""

  def __init__(self, code: str, message: str) -> None:
    super().__init__(message)
    self.code = code
    self.message = message


@dataclasses.dataclass
class JobRecord:
  """Mutable state record for one MCP-managed batch or GUI process."""

  job_id: str
  app_key: str
  app_name: str
  mode: str
  language: str
  argv: list[str]
  work_dir: str
  token: str
  token_path: str
  host: hosts.ExecutionHost
  status: str = "QUEUED"
  pid: int = 0
  rc: int | None = None
  stdout: str = ""
  stderr: str = ""
  workdir_log: str = ""
  script_path: str = ""
  screenshot_path: str = ""
  created_at: float = dataclasses.field(default_factory=time.time)
  started_at: float | None = None
  finished_at: float | None = None
  queued_wait_s: float = 0.0
  seeded_from_store: bool = False
  warnings: list[str] = dataclasses.field(default_factory=list)
  diagnosis: dict[str, Any] = dataclasses.field(default_factory=dict)

  def to_summary_dict(self) -> dict[str, Any]:
    return {
        "job_id": self.job_id,
        "app": self.app_name,
        "app_key": self.app_key,
        "mode": self.mode,
        "language": self.language,
        "status": self.status,
        "pid": self.pid,
        "rc": self.rc,
        "work_dir": self.work_dir,
        "host_kind": self.host.kind,
        "host_label": self.host.host_label,
        "created_at": self.created_at,
        "started_at": self.started_at,
        "finished_at": self.finished_at,
        "queued_wait_s": round(self.queued_wait_s, 3),
    }

  def to_result_dict(self, *, include_logs: bool = True) -> dict[str, Any]:
    """Serializes job metadata, argv, diagnosis, and optional stdout/stderr."""
    if self.diagnosis:
      diagnosis = dict(self.diagnosis)
    else:
      diagnosis = parsers.diagnose_batch_execution(
          self.rc,
          stdout=self.stdout,
          stderr=self.stderr,
          log_text=self.workdir_log,
          status=self.status,
      )
    payload = self.to_summary_dict()
    payload.update({
        "argv": list(self.argv),
        "script_path": self.script_path,
        "screenshot_path": self.screenshot_path,
        "warnings": list(self.warnings),
        "diagnosis": diagnosis,
    })
    if include_logs:
      payload["stdout"] = self.stdout
      payload["stderr"] = self.stderr
      payload["workdir_log"] = self.workdir_log
      payload["log_lines"] = list(diagnosis.get("log_lines") or [])
    return payload


def _safe_local_relpath(local_root: str, relpath: str) -> str:
  """Resolves `relpath` inside `local_root`, blocking `..` or absolute paths."""
  norm = relpath.replace("\\", "/").strip("/")
  segs = [s for s in norm.split("/") if s and s != "."]
  if not segs or ".." in segs or ":" in segs[0]:
    raise JobError(
        "UNSAFE_REMOTE_PATH",
        f"Refusing unsafe relative artifact path {relpath!r}.",
    )
  real_root = os.path.realpath(os.path.abspath(local_root))
  joined = os.path.realpath(os.path.join(real_root, *segs))
  if os.path.commonpath([real_root, joined]) != real_root:
    raise JobError(
        "UNSAFE_REMOTE_PATH",
        f"Artifact path {relpath!r} escapes local directory {real_root}.",
    )
  return joined


class JobStore:
  """Manages Sigrity batch/GUI jobs, solver collision queuing, and PID tokens."""

  def __init__(
      self,
      *,
      registry: app_registry.AppRegistry | None = None,
      poll_interval_s: float = 0.5,
      store_dir: str | None = None,
      default_host: hosts.ExecutionHost | None = None,
  ) -> None:
    self._registry = registry or app_registry.load_registry()
    self._poll_interval_s = poll_interval_s
    self._server_nonce = secrets.token_hex(8)
    self._lock = threading.RLock()
    self._seq = 0
    self._jobs: dict[str, JobRecord] = {}
    self._jobs_by_pid: dict[int, JobRecord] = {}
    self._store_dir = (
        store_dir
        if store_dir is not None
        else os.environ.get("SIGRITY_MCP_JOB_STORE_DIR", "")
    ).strip()
    self._default_host = default_host
    if self._store_dir:
      self._load_persisted_jobs()

  def _persist_job(self, rec: JobRecord) -> None:
    """Writes job state to `SIGRITY_MCP_JOB_STORE_DIR` when configured."""
    if not self._store_dir:
      return
    try:
      os.makedirs(self._store_dir, exist_ok=True)
      data = rec.to_result_dict(include_logs=True)
      data["workdir"] = rec.work_dir
      data["token"] = rec.token
      data["token_path"] = rec.token_path
      data["server_nonce"] = self._server_nonce
      with open(
          os.path.join(self._store_dir, f"{rec.job_id}.json"),
          "w",
          encoding="utf-8",
      ) as fp:
        json.dump(data, fp, indent=2)
    except OSError:
      pass

  def _load_persisted_jobs(self) -> None:
    """Loads persisted or harness-seeded jobs from `SIGRITY_MCP_JOB_STORE_DIR`."""
    if not self._store_dir or not os.path.isdir(self._store_dir):
      return
    raw_items: dict[str, dict[str, Any]] = {}
    index_path = os.path.join(self._store_dir, "jobs.json")
    if os.path.isfile(index_path):
      try:
        with open(index_path, "r", encoding="utf-8") as fp:
          parsed_idx = json.load(fp)
        if isinstance(parsed_idx, dict):
          jobs_map = parsed_idx.get("jobs", parsed_idx)
          if isinstance(jobs_map, dict):
            for k, v in jobs_map.items():
              if isinstance(v, dict):
                raw_items[str(v.get("job_id") or k)] = v
          elif isinstance(jobs_map, list):
            for v in jobs_map:
              if isinstance(v, dict) and v.get("job_id"):
                raw_items[str(v["job_id"])] = v
      except (OSError, ValueError):
        pass

    for entry in sorted(os.listdir(self._store_dir)):
      if not entry.endswith(".json") or entry == "jobs.json":
        continue
      fpath = os.path.join(self._store_dir, entry)
      if not os.path.isfile(fpath):
        continue
      try:
        with open(fpath, "r", encoding="utf-8") as fp:
          parsed_item = json.load(fp)
        if isinstance(parsed_item, dict) and parsed_item.get("job_id"):
          raw_items[str(parsed_item["job_id"])] = parsed_item
      except (OSError, ValueError):
        continue

    if not raw_items:
      return

    exec_host = self._default_host
    if exec_host is None:
      exec_host = hosts.HostRouter().resolve(target="auto")

    for jid, item in raw_items.items():
      app_raw = str(item.get("app") or item.get("app_key") or "PowerDC")
      try:
        spec = self._registry.resolve(app_raw)
        app_key = spec.key
        app_name = spec.name
      except app_registry.AppRegistryError:
        app_key = app_raw.lower()
        app_name = app_raw

      pid = int(item.get("pid") or 0)
      work_dir = str(
          item.get("work_dir")
          or item.get("workdir")
          or exec_host.join_path(exec_host.work_root, jid)
      )
      status_raw = str(item.get("status") or "COMPLETED").strip().lower()
      status = STATUS_ALIASES.get(status_raw, status_raw.upper())
      rc_val = item.get("rc", item.get("returncode"))
      rc_int = (
          int(rc_val)
          if isinstance(rc_val, int) and not isinstance(rc_val, bool)
          else None
      )

      if isinstance(exec_host, hosts.FakeHost):
        token, token_path = self._stamp_workdir_token(
            exec_host,
            work_dir=work_dir,
            job_id=jid,
            app_name=app_name,
            mode=str(item.get("mode") or "headless"),
            pid=pid,
        )
        for seeded_file in item.get("files") or []:
          if isinstance(seeded_file, str) and os.path.isfile(seeded_file):
            exec_host.stage_input_file(seeded_file, work_dir)
      else:
        token = str(item.get("token") or "")
        token_path = str(
            item.get("token_path")
            or exec_host.join_path(work_dir, TOKEN_FILENAME)
        )

      saved_diag = item.get("diagnosis")
      rec = JobRecord(
          job_id=jid,
          app_key=app_key,
          app_name=app_name,
          mode=str(item.get("mode") or "headless"),
          language=str(item.get("language") or "tcl"),
          argv=[str(a) for a in item.get("argv") or []],
          work_dir=work_dir,
          token=token,
          token_path=token_path,
          host=exec_host,
          status=status,
          pid=pid,
          rc=rc_int,
          stdout=str(item.get("stdout") or ""),
          stderr=str(item.get("stderr") or ""),
          workdir_log=str(item.get("workdir_log") or ""),
          seeded_from_store=True,
          diagnosis=(
              dict(saved_diag)
              if status != "RUNNING" and isinstance(saved_diag, dict)
              else {}
          ),
      )
      with self._lock:
        self._jobs[jid] = rec
        if pid > 0:
          self._jobs_by_pid[pid] = rec

  def _next_job_id(self) -> str:
    with self._lock:
      self._seq += 1
      seq = self._seq
    ts = int(time.time() * 1000)
    rand = secrets.token_hex(3)
    return f"job_{ts}_{seq:04d}_{rand}"

  def _owned_active_pids(self) -> set[int]:
    with self._lock:
      return {
          rec.pid
          for rec in self._jobs.values()
          if rec.pid > 0 and rec.status in ("QUEUED", "RUNNING")
      }

  def _detect_external_solvers(
      self, host: hosts.ExecutionHost
  ) -> list[dict[str, Any]]:
    """Lists active Sigrity batch processes not owned by this server."""
    owned = self._owned_active_pids()
    external: list[dict[str, Any]] = []
    for proc in host.list_processes():
      try:
        pid = int(proc.get("pid", 0))
      except (TypeError, ValueError):
        continue
      if pid in owned:
        continue
      stem = str(proc.get("name") or "").lower().removesuffix(".exe")
      if stem in hosts.SOLVER_PROCESS_NAMES:
        external.append(dict(proc))
    return external

  def wait_for_solver_slot(
      self,
      host: hosts.ExecutionHost,
      *,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
  ) -> tuple[float, list[str]]:
    """Waits for external Sigrity batch processes unless `allow_concurrent`."""
    warnings: list[str] = []
    t0 = time.monotonic()
    ext = self._detect_external_solvers(host)
    if not ext:
      return 0.0, warnings

    if allow_concurrent:
      desc = ", ".join(f"{p.get('name')}(pid={p.get('pid')})" for p in ext[:5])
      warnings.append(
          "Proceeding concurrently alongside active external solver(s):"
          f" {desc}."
      )
      return 0.0, warnings

    deadline = t0 + max(0.0, float(queue_timeout))
    while ext and time.monotonic() < deadline:
      remaining = deadline - time.monotonic()
      sleep_s = min(self._poll_interval_s, max(0.01, remaining))
      time.sleep(sleep_s)
      ext = self._detect_external_solvers(host)

    waited = time.monotonic() - t0
    if ext:
      desc = ", ".join(f"{p.get('name')}(pid={p.get('pid')})" for p in ext[:5])
      raise JobError(
          "SOLVER_BUSY_QUEUE_TIMEOUT",
          f"Timed out after {waited:.2f}s waiting for external Sigrity batch"
          f" process(es) to finish: {desc}. Wait for the user's run to"
          " complete or pass allow_concurrent=True if concurrent seat/CPU"
          " usage is safe.",
      )
    return waited, warnings

  def _stamp_workdir_token(
      self,
      host: hosts.ExecutionHost,
      *,
      work_dir: str,
      job_id: str,
      app_name: str,
      mode: str,
      pid: int = 0,
  ) -> tuple[str, str]:
    """Creates `work_dir` and writes `.sigrity_mcp_token` for ownership checks."""
    token = f"sigrity_tok_{self._server_nonce}_{job_id}_{secrets.token_hex(6)}"
    token_path = host.join_path(work_dir, TOKEN_FILENAME)
    host.mkdirs(work_dir)
    payload = {
        "job_id": job_id,
        "token": token,
        "server_nonce": self._server_nonce,
        "app": app_name,
        "mode": mode,
        "pid": pid,
        "created_at": time.time(),
    }
    host.write_text_file(token_path, json.dumps(payload, indent=2) + "\n")
    return token, token_path

  def _verify_record_token(self, rec: JobRecord) -> bool:
    """Verifies that the job workdir token file matches this server's token."""
    try:
      raw = rec.host.read_text_file(rec.token_path, max_bytes=16_384)
      parsed = json.loads(raw)
    except (hosts.HostError, ValueError, OSError):
      return False
    return (
        isinstance(parsed, dict)
        and parsed.get("token") == rec.token
        and parsed.get("job_id") == rec.job_id
        and parsed.get("server_nonce") == self._server_nonce
    )

  def _collect_workdir_log_text(
      self, host: hosts.ExecutionHost, work_dir: str
  ) -> str:
    """Reads companion `.log`, `.runlog`, `.err`, and `_resource.txt` files in `work_dir`."""
    if not work_dir:
      return ""
    try:
      entries = host.list_dir_files(work_dir)
    except hosts.HostError:
      return ""

    candidates: list[tuple[int, str]] = []
    for item in entries:
      rel = str(item.get("relpath") or "")
      if not rel:
        continue
      base_low = os.path.basename(rel.replace("\\", "/")).lower()
      if base_low in (TOKEN_FILENAME, "stdout.log", "stderr.log"):
        continue
      low_rel = rel.lower()
      if low_rel.endswith((".log", ".runlog", "_resource.txt", ".err")):
        prio = (
            0
            if base_low == "amlibgen.log"
            else (1 if base_low != "solver_batch.log" else 2)
        )
        candidates.append((prio, rel))

    candidates.sort(key=lambda pair: (pair[0], pair[1].lower()))
    log_chunks: list[str] = []
    for _, rel in candidates[:8]:
      try:
        chunk = host.read_text_file(
            host.join_path(work_dir, rel), max_bytes=32_768
        )
      except hosts.HostError:
        continue
      if chunk:
        log_chunks.append(chunk)
    return "\n".join(log_chunks)

  def _refresh_record(self, rec: JobRecord) -> None:
    """Updates `rec.status`, `rec.rc`, and `rec.diagnosis` from exit markers/PID."""
    if rec.status != "RUNNING":
      if not rec.diagnosis and rec.status in (
          "COMPLETED",
          "FAILED",
          "CANCELLED",
          "CLOSED",
      ):
        rec.diagnosis = parsers.diagnose_batch_execution(
            rec.rc,
            stdout=rec.stdout,
            stderr=rec.stderr,
            log_text=rec.workdir_log,
            status=rec.status,
        )
      return

    rc_path = (
        rec.host.join_path(rec.work_dir, EXIT_CODE_FILENAME)
        if rec.work_dir
        else ""
    )
    has_rc, rc = (
        _read_exit_code_file(rec.host, rc_path) if rc_path else (False, None)
    )
    if not has_rc:
      if (
          rec.pid <= 0
          or rec.seeded_from_store
          or rec.host.is_pid_alive(rec.pid)
      ):
        return
      if rc_path:
        has_rc, rc = _read_exit_code_file(rec.host, rc_path)

    rec.rc = rc
    rec.finished_at = rec.finished_at or time.time()
    if rec.work_dir:
      out_log = rec.host.join_path(rec.work_dir, "stdout.log")
      if not rec.stdout and rec.host.file_exists(out_log):
        try:
          rec.stdout = rec.host.read_text_file(out_log)
        except hosts.HostError:
          pass
      err_log = rec.host.join_path(rec.work_dir, "stderr.log")
      if not rec.stderr and rec.host.file_exists(err_log):
        try:
          rec.stderr = rec.host.read_text_file(err_log)
        except hosts.HostError:
          pass
      if not rec.workdir_log:
        rec.workdir_log = self._collect_workdir_log_text(rec.host, rec.work_dir)

    if has_rc and rc is not None:
      diag = parsers.diagnose_batch_execution(
          rc,
          stdout=rec.stdout,
          stderr=rec.stderr,
          log_text=rec.workdir_log,
      )
      rec.diagnosis = diag
      rec.status = "COMPLETED" if diag.get("run_ok") else "FAILED"
    elif not has_rc and rec.mode.strip().lower() in ("gui", "gui_session1"):
      rec.status = "COMPLETED"
      rec.diagnosis = parsers.diagnose_batch_execution(
          None,
          stdout=rec.stdout,
          stderr=rec.stderr,
          log_text=rec.workdir_log,
          status="COMPLETED",
      )
    else:
      rec.status = "FAILED"
      rec.diagnosis = parsers.diagnose_batch_execution(
          None,
          stdout=rec.stdout,
          stderr=rec.stderr,
          log_text=rec.workdir_log,
          status="FAILED",
      )

    for diag_warn in rec.diagnosis.get("warnings") or ():
      if diag_warn not in rec.warnings:
        rec.warnings.append(str(diag_warn))
    self._persist_job(rec)

  def register_and_launch(
      self,
      *,
      spec: app_registry.AppSpec,
      norm_mode: str,
      argv: Sequence[str],
      host: hosts.ExecutionHost,
      work_dir: str = "",
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      capture_screenshot: bool = False,
      screenshot_delay: float = 4.0,
      timeout: float = 60.0,
  ) -> JobRecord:
    """Creates an isolated job workdir + token and launches `spec` (`gui|headless`)."""
    preflight = host.check_license_tcp_preflight()
    if not preflight.ok:
      raise hosts.HostError(
          preflight.error_code,
          preflight.error_message,
          details=preflight.to_error_details(),
      )
    waited_s, warnings = self.wait_for_solver_slot(
        host,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
    )
    job_id = self._next_job_id()
    effective_work_dir = work_dir.strip() or host.join_path(
        host.work_root, job_id
    )
    token, token_path = self._stamp_workdir_token(
        host,
        work_dir=effective_work_dir,
        job_id=job_id,
        app_name=spec.name,
        mode=norm_mode,
    )
    local_shot = ""
    if capture_screenshot:
      fd, local_shot = tempfile.mkstemp(
          prefix=f"sigrity_{job_id}_", suffix=".png"
      )
      os.close(fd)

    rec = JobRecord(
        job_id=job_id,
        app_key=spec.key,
        app_name=spec.name,
        mode=norm_mode,
        language="gui" if norm_mode == "gui" else "cli",
        argv=[str(a) for a in argv],
        work_dir=effective_work_dir,
        token=token,
        token_path=token_path,
        host=host,
        status="RUNNING",
        started_at=time.time(),
        queued_wait_s=waited_s,
        warnings=warnings,
    )

    spawned = host.spawn_process(
        argv,
        cwd=effective_work_dir,
        work_dir=effective_work_dir,
        gui=(norm_mode == "gui"),
        capture_screenshot=capture_screenshot,
        screenshot_delay=screenshot_delay,
        screenshot_local_path=local_shot,
        timeout=timeout,
    )
    rec.pid = int(spawned.pid)
    rec.screenshot_path = spawned.screenshot_local_path
    # Update token file with the launched numeric PID.
    host.write_text_file(
        token_path,
        json.dumps(
            {
                "job_id": job_id,
                "token": token,
                "server_nonce": self._server_nonce,
                "app": spec.name,
                "mode": norm_mode,
                "pid": rec.pid,
                "created_at": rec.created_at,
            },
            indent=2,
        )
        + "\n",
    )

    with self._lock:
      self._jobs[job_id] = rec
      if rec.pid > 0:
        self._jobs_by_pid[rec.pid] = rec
    self._persist_job(rec)
    return rec

  def execute_script_job(
      self,
      *,
      spec: app_registry.AppSpec,
      norm_lang: str,
      prepared_script: str,
      script_ext: str,
      argv_builder: Any,
      script_builder: Any = None,
      host: hosts.ExecutionHost,
      input_files: Sequence[str] = (),
      blocking: bool = True,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      warnings: Sequence[str] = (),
      timeout: float = 300.0,
  ) -> JobRecord:
    """Stages script + inputs in a token-stamped workdir and runs or spawns."""
    preflight = host.check_license_tcp_preflight()
    if not preflight.ok:
      raise hosts.HostError(
          preflight.error_code,
          preflight.error_message,
          details=preflight.to_error_details(),
      )
    waited_s, slot_warnings = self.wait_for_solver_slot(
        host,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
    )
    job_id = self._next_job_id()
    work_dir = host.join_path(host.work_root, job_id)
    token, token_path = self._stamp_workdir_token(
        host,
        work_dir=work_dir,
        job_id=job_id,
        app_name=spec.name,
        mode="headless",
    )
    for src_file in input_files:
      host.stage_input_file(src_file, work_dir)

    script_filename = f"run_script{script_ext}"
    remote_script_path = host.join_path(work_dir, script_filename)
    effective_script = (
        script_builder(remote_script_path)
        if callable(script_builder)
        else prepared_script
    )
    if norm_lang != "cli" or effective_script.strip():
      host.write_text_file(remote_script_path, effective_script)

    argv = argv_builder(remote_script_path)
    rec = JobRecord(
        job_id=job_id,
        app_key=spec.key,
        app_name=spec.name,
        mode="headless",
        language=norm_lang,
        argv=[str(a) for a in argv],
        work_dir=work_dir,
        token=token,
        token_path=token_path,
        host=host,
        script_path=remote_script_path,
        status="RUNNING",
        started_at=time.time(),
        queued_wait_s=waited_s,
        warnings=[*warnings, *slot_warnings],
    )
    with self._lock:
      self._jobs[job_id] = rec

    # `Commander.exe` (`commander_json`) communicates with the persistent
    # Windows `Celsius EC Solver Queue` service, which can retain a handle on
    # the caller's working directory; run it from `work_root` while passing the
    # absolute `remote_script_path` inside `work_dir`.
    exec_cwd = (
        host.work_root if spec.cli_family == "commander_json" else work_dir
    )

    if not blocking:
      spawned = host.spawn_process(
          argv,
          cwd=exec_cwd,
          work_dir=work_dir,
          gui=False,
          timeout=min(timeout, 60.0),
      )
      rec.pid = int(spawned.pid)
      host.write_text_file(
          token_path,
          json.dumps(
              {
                  "job_id": job_id,
                  "token": token,
                  "server_nonce": self._server_nonce,
                  "app": spec.name,
                  "mode": "headless",
                  "pid": rec.pid,
                  "created_at": rec.created_at,
              },
              indent=2,
          )
          + "\n",
      )
      with self._lock:
        if rec.pid > 0:
          self._jobs_by_pid[rec.pid] = rec
      self._persist_job(rec)
      return rec

    exec_res = host.run_command(argv, cwd=exec_cwd, timeout=timeout)
    rec.pid = int(exec_res.pid)
    rec.rc = int(exec_res.rc)
    rec.stdout = exec_res.stdout
    rec.stderr = exec_res.stderr
    rec.finished_at = time.time()
    workdir_log_text = self._collect_workdir_log_text(host, work_dir)
    rec.workdir_log = workdir_log_text
    diag = parsers.diagnose_batch_execution(
        exec_res.rc,
        stdout=exec_res.stdout,
        stderr=exec_res.stderr,
        log_text=workdir_log_text,
        timed_out=exec_res.timed_out,
    )
    rec.diagnosis = diag
    if diag.get("run_ok"):
      for diag_warn in diag.get("warnings") or ():
        if diag_warn not in rec.warnings:
          rec.warnings.append(str(diag_warn))
    rec.status = "COMPLETED" if diag.get("run_ok") else "FAILED"
    with self._lock:
      if rec.pid > 0:
        self._jobs_by_pid[rec.pid] = rec
    self._persist_job(rec)
    return rec

  def list_jobs(
      self, *, status: str = "", app: str = "", limit: int = 50
  ) -> list[dict[str, Any]]:
    """Lists tracked jobs with optional status and app filters."""
    status_norm = ""
    if status.strip():
      s_key = status.strip().lower()
      if s_key not in STATUS_ALIASES:
        valid = ", ".join(sorted(set(STATUS_ALIASES.values())))
        raise JobError(
            "INVALID_ARGUMENT",
            f"Unknown job status filter {status!r}; choose from: {valid}.",
        )
      status_norm = STATUS_ALIASES[s_key]

    app_spec = self._registry.resolve(app) if app.strip() else None
    max_items = max(1, min(int(limit), 500))

    with self._lock:
      records = list(reversed(list(self._jobs.values())))
      matched: list[dict[str, Any]] = []
      for rec in records:
        self._refresh_record(rec)
        if status_norm and rec.status != status_norm:
          continue
        if app_spec is not None and rec.app_key != app_spec.key:
          continue
        matched.append(rec.to_summary_dict())
        if len(matched) >= max_items:
          break
      return matched

  def get_job(self, job_id: str) -> JobRecord:
    """Returns the tracked `JobRecord` for `job_id` after refreshing status."""
    if not isinstance(job_id, str) or not job_id.strip():
      raise JobError("INVALID_ARGUMENT", "job_id must be a non-empty string.")
    with self._lock:
      rec = self._jobs.get(job_id.strip())
      if rec is None:
        raise JobError(
            "JOB_NOT_FOUND",
            f"Unknown job_id {job_id!r}. Call list_jobs to inspect active and"
            " completed server jobs.",
        )
      self._refresh_record(rec)
      return rec

  def cancel_job(self, job_id: str, *, timeout: float = 30.0) -> dict[str, Any]:
    """Stops a server-owned job after verifying both PID and workdir token."""
    rec = self.get_job(job_id)
    if not self._verify_record_token(rec):
      raise JobError(
          "TOKEN_VERIFICATION_FAILED",
          f"Refusing to cancel {rec.job_id}: workdir ownership token mismatch"
          f" at {rec.token_path}.",
      )

    if (
        rec.status in ("COMPLETED", "FAILED", "CANCELLED", "CLOSED")
        or rec.pid <= 0
    ):
      return {
          "ok": True,
          "job_id": rec.job_id,
          "status": rec.status,
          "pid": rec.pid,
          "cancelled": False,
          "already_finished": True,
      }

    term = rec.host.terminate_pid(
        rec.pid, match_token=rec.token, timeout=timeout
    )
    rec.status = "CANCELLED"
    rec.finished_at = time.time()
    return {
        "ok": True,
        "job_id": rec.job_id,
        "status": rec.status,
        "pid": rec.pid,
        "cancelled": bool(term.get("stopped", True)),
        "already_finished": bool(term.get("already_exited", False)),
    }

  def find_running_pid_for_app(self, app_key: str) -> int | None:
    """Returns the newest active server-owned PID for `app_key`, if any."""
    with self._lock:
      for rec in reversed(list(self._jobs.values())):
        if rec.app_key == app_key and rec.pid > 0 and rec.status == "RUNNING":
          return rec.pid
    return None

  def close_owned_app(
      self,
      *,
      app: str = "",
      pid: int | None = None,
      job_id: str = "",
      timeout: float = 30.0,
  ) -> dict[str, Any]:
    """Closes a server-launched application strictly by owned PID + token."""
    if pid is not None and (isinstance(pid, bool) or int(pid) <= 0):
      raise JobError(
          "UNTRACKED_OR_INVALID_PID",
          f"Refusing to close invalid PID {pid!r}. Pass a positive PID"
          " returned by launch_app or a server-owned job_id.",
      )

    expected_spec = self._registry.resolve(app) if app.strip() else None
    rec: JobRecord | None = None
    with self._lock:
      if job_id.strip():
        rec = self._jobs.get(job_id.strip())
        if rec is None:
          raise JobError("JOB_NOT_FOUND", f"Unknown job_id {job_id!r}.")
      elif pid is not None:
        rec = self._jobs_by_pid.get(int(pid))
        if rec is None:
          raise JobError(
              "UNTRACKED_OR_INVALID_PID",
              f"Refusing to close PID {pid}: PID was not started by this MCP"
              " server (never killing external user processes).",
          )
      elif expected_spec is not None:
        # Match an active server-owned GUI session for `expected_spec`.
        candidates = [
            r
            for r in reversed(list(self._jobs.values()))
            if r.app_key == expected_spec.key
            and r.pid > 0
            and r.status == "RUNNING"
        ]
        if not candidates:
          raise JobError(
              "NO_OWNED_PROCESS",
              f"No active server-owned process found for {expected_spec.name}."
              " Pass the pid or job_id returned by launch_app.",
          )
        rec = candidates[0]
      else:
        raise JobError(
            "INVALID_ARGUMENT",
            "Pass pid, job_id, or app corresponding to a server-launched"
            " session.",
        )

    if expected_spec is not None and rec.app_key != expected_spec.key:
      raise JobError(
          "APP_PID_MISMATCH",
          f"Owned PID {rec.pid} belongs to {rec.app_name}, not"
          f" {expected_spec.name}.",
      )

    if not self._verify_record_token(rec):
      raise JobError(
          "TOKEN_VERIFICATION_FAILED",
          f"Refusing to close PID {rec.pid}: workdir token verification"
          " failed.",
      )

    term = rec.host.terminate_pid(
        rec.pid, match_token=rec.token, timeout=timeout
    )
    rec.status = "CLOSED"
    rec.finished_at = time.time()
    return {
        "ok": True,
        "app": rec.app_name,
        "job_id": rec.job_id,
        "pid": rec.pid,
        "closed": bool(term.get("stopped", True)),
        "already_exited": bool(term.get("already_exited", False)),
    }

  def fetch_job_files(
      self,
      job_id: str,
      *,
      local_dir: str = "",
      patterns: Sequence[str] | None = None,
      timeout: float = 120.0,
  ) -> dict[str, Any]:
    """Downloads output files from a job's workdir into `local_dir`."""
    rec = self.get_job(job_id)
    dest_root = (
        os.path.abspath(local_dir.strip())
        if local_dir.strip()
        else tempfile.mkdtemp(prefix=f"sigrity_artifacts_{rec.job_id}_")
    )
    os.makedirs(dest_root, exist_ok=True)
    entries = rec.host.list_dir_files(rec.work_dir)
    pats = [str(p) for p in patterns or () if str(p).strip()]

    downloaded: list[dict[str, Any]] = []
    for item in entries:
      rel = str(item.get("relpath") or "")
      if not rel:
        continue
      base = os.path.basename(rel.replace("\\", "/"))
      if base in _INTERNAL_WORKDIR_FILES and not pats:
        continue
      if pats and not any(
          fnmatch.fnmatch(base, p) or fnmatch.fnmatch(rel.replace("\\", "/"), p)
          for p in pats
      ):
        continue
      dst_local = _safe_local_relpath(dest_root, rel)
      remote_file = rec.host.join_path(rec.work_dir, rel)
      dl = rec.host.download_file(remote_file, dst_local, timeout=timeout)
      downloaded.append({
          "relpath": rel.replace("\\", "/"),
          "local_path": dst_local,
          "bytes": int(
              dl.get("bytes", item.get("bytes", item.get("size", 0)))
              or (
                  os.path.getsize(dst_local) if os.path.isfile(dst_local) else 0
              )
          ),
      })

    return {
        "ok": True,
        "job_id": rec.job_id,
        "work_dir": rec.work_dir,
        "local_dir": dest_root,
        "file_count": len(downloaded),
        "files": downloaded,
    }
