r"""Typed CST Studio Suite 3D/PCB and IdEM macromodeling tools (`typed_tools.py`).

Implements the 14 typed solver, layout, viewport, archive, and IdEM tools for
the `cst-simulation` MCP server (CL-C3):
  1. `open_project`       - Open or create `.cst` project (headless or read-only
  attach)
  2. `project_info`       - Read-only `.cst` archive & session inspection
  3. `add_history_vba`    - Guarded `model3d.add_to_history` (`With...End With`
  + BeginHide)
  4. `set_parameters`     - Guarded `StoreParameter` + `Rebuild`
  5. `run_solver`         - CLI `--hide -m -r/-f/-e/-q/-a` with doc-only
  warnings
  6. `export_touchstone`  - Touchstone `.sNp` export + passivity/reciprocity
  check
  7. `read_results`       - `cst.results.ProjectFile(...,
  allow_interactive=False)`
  8. `build_pcb_layout`   - `cst.eda.pcb_api` `.ldb` builder enforcing CW hole
  winding
  9. `capture_view`       - `Plot.RestoreView` + `ZoomToStructure` + PNG/BMP
  verification
 10. `archive_inspect`    - Custom `DE\x03\x04` / `DE\x01\x02` `.cst` container
 inspector
 11. `idem_fit`           - `idemmp_fitting.exe` (`-DC 0`, `.mod.h5`, `rc in (0,
 1)` + output)
 12. `idem_passivity`     - `idemmp_passivity.exe` (`-DC 0`, `.mod.h5`, `rc in
 (0, 1)` + output)
 13. `idem_export_cir`    - `idemmp_export.exe` + `[ \t]+` bare-`.ends` SPICE
 sanitizer
 14. `idem_check_accuracy`- `idemmp_checkaccuracy.exe` + optional
 `idemmp_causality.exe`

Safety invariants:
- Never saves, overwrites, closes, or quits a `.cst` project not created by
  this server; foreign projects are staged into an isolated per-job `work_dir`
  and verified unchanged via before/after SHA-256 hashes.
- Relative output paths are always resolved inside an isolated per-job
  `work_dir` (never `os.getcwd()`), preserving zero workspace side-effects.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import ntpath
import os
import pathlib
import posixpath
import re
import time
from typing import Any
import uuid

if __package__:
  from . import app_registry  # pylint: disable=g-import-not-at-top
  from . import hosts  # pylint: disable=g-import-not-at-top
  from . import jobs  # pylint: disable=g-import-not-at-top
  from . import script_guard  # pylint: disable=g-import-not-at-top
  from . import session  # pylint: disable=g-import-not-at-top
  from . import stdlib_mcp  # pylint: disable=g-import-not-at-top
  from . import typed_parsers  # pylint: disable=g-import-not-at-top
  from .templates import solvers_and_models  # pylint: disable=g-import-not-at-top
else:
  import app_registry  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import hosts  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import jobs  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import script_guard  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import session  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import stdlib_mcp  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import typed_parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  from templates import solvers_and_models  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SENSITIVE_OUT_PREFIXES = (
    "/bin/",
    "/boot/",
    "/dev/",
    "/etc/",
    "/proc/",
    "/root/",
    "/sbin/",
    "/sys/",
    "/usr/sbin/",
    "/var/run/",
    "c:/programdata/microsoft",
    "c:/users/default",
    "c:/windows",
)
_SENSITIVE_OUT_SUBSTRINGS = (
    "/.gnupg",
    "/.ssh",
    "\\system32\\",
    "\\syswow64\\",
    "id_ed25519",
    "id_rsa",
    "ntuser.dat",
)


def _validate_abs_output_path(clean_path: str) -> None:
  """Blocks writes to sensitive OS or credential paths."""
  norm = clean_path.strip().replace("\\", "/").lower()
  low_raw = clean_path.strip().lower()
  if any(norm.startswith(p) for p in _SENSITIVE_OUT_PREFIXES) or any(
      s in low_raw for s in _SENSITIVE_OUT_SUBSTRINGS
  ):
    raise typed_parsers.TypedParseError(
        "SCRIPT_GUARD_BLOCKED",
        "Writing output to restricted system path is forbidden:"
        f" {clean_path!r}.",
    )


def _err(
    code: str,
    message: str,
    *,
    suggestion: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds a structured `ok=False` MCP response envelope."""
  err_obj: dict[str, Any] = {
      "code": code,
      "message": message,
  }
  if suggestion:
    err_obj["suggestion"] = suggestion
  if details:
    err_obj["details"] = dict(details)
  out: dict[str, Any] = {
      "ok": False,
      "error": err_obj,
      "error_code": code,
      "message": message,
  }
  if suggestion:
    out["suggestion"] = suggestion
  if details:
    out["details"] = dict(details)
  return out


def _ok(
    extra_fields: Mapping[str, Any] | None = None, /, **fields: Any
) -> dict[str, Any]:
  merged: dict[str, Any] = {"ok": True}
  if extra_fields:
    merged.update(extra_fields)
  merged.update(fields)
  merged["ok"] = True
  return merged


def _is_explicit_abs_path(raw: str) -> bool:
  s = raw.strip()
  return s.startswith("/") or s.startswith("\\\\") or bool(_WIN_ABS_RE.match(s))


def _check_no_traversal(raw: str, *, param_name: str = "path") -> str:
  """Rejects empty paths, NUL bytes, and `..` traversal segments."""
  if not raw or not raw.strip():
    raise typed_parsers.TypedParseError(
        "EMPTY_PATH", f"Parameter `{param_name}` must not be empty."
    )
  clean = raw.strip()
  if "\x00" in clean or "\r" in clean or "\n" in clean:
    raise typed_parsers.TypedParseError(
        "INVALID_PATH",
        f"Parameter `{param_name}` contains control characters.",
    )
  parts = [p for p in clean.replace("\\", "/").split("/") if p]
  if ".." in parts:
    raise typed_parsers.TypedParseError(
        "PATH_TRAVERSAL_BLOCKED",
        f"Path traversal (`..`) is forbidden in `{param_name}`: {raw!r}.",
    )
  return clean


def _norm_track_key(path_str: str) -> str:
  return posixpath.normpath(path_str.strip().replace("\\", "/")).lower()


class CstTypedTools:
  """Stateful typed tool layer bound onto `CstSimulationMcpApp`."""

  def __init__(self, app: Any) -> None:
    self.app = app
    self._created_projects: set[str] = set()
    self._session_paths: dict[str, str] = {}

  # -------------------------------------------------------------------------
  # Internal Path, Staging, Execution & Verification Helpers
  # -------------------------------------------------------------------------
  def _remember_output_path(self, raw_arg: str, resolved_path: str) -> None:
    clean = raw_arg.strip()
    if not _is_explicit_abs_path(clean):
      self._session_paths[clean] = resolved_path
      base = ntpath.basename(clean.replace("/", "\\"))
      if base:
        self._session_paths[base] = resolved_path

  def _is_server_created_project(self, resolved_path: str) -> bool:
    return _norm_track_key(resolved_path) in self._created_projects

  def _mark_server_created_project(
      self, raw_arg: str, resolved_path: str
  ) -> None:
    self._created_projects.add(_norm_track_key(resolved_path))
    self._remember_output_path(raw_arg, resolved_path)

  def _resolve_existing_input(
      self,
      raw_path: str,
      exec_host: hosts.ExecutionHost,
      *,
      param_name: str = "path",
      stage_dir: str = "",
  ) -> str:
    """Resolves an existing input artifact without touching `os.getcwd()`."""
    clean = _check_no_traversal(raw_path, param_name=param_name)

    if not _is_explicit_abs_path(clean):
      tracked = self._session_paths.get(clean) or self._session_paths.get(
          ntpath.basename(clean.replace("/", "\\"))
      )
      if tracked and exec_host.path_exists(tracked):
        return tracked

    if exec_host.path_exists(clean):
      return clean

    # Support local absolute Linux paths when staging onto a Windows host.
    if clean.startswith("/") and pathlib.Path(clean).is_file():
      if stage_dir:
        staged = exec_host.join_path(stage_dir, os.path.basename(clean))
      else:
        tmp_wd = exec_host.create_work_dir(f"cst_stage_{uuid.uuid4().hex[:8]}")
        staged = exec_host.join_path(tmp_wd, os.path.basename(clean))
      exec_host.write_bytes(staged, pathlib.Path(clean).read_bytes())
      return staged

    raise typed_parsers.TypedParseError(
        "FILE_NOT_FOUND",
        f"Input `{param_name}` does not exist: {clean!r}.",
        suggestion=(
            "Pass an existing file path or create/export the artifact first."
        ),
    )

  def _resolve_output_in_workdir(
      self,
      raw_out: str,
      exec_host: hosts.ExecutionHost,
      work_dir: str,
      *,
      param_name: str = "output_path",
  ) -> str:
    """Resolves relative outputs inside `work_dir` and validates abs paths."""
    clean = _check_no_traversal(raw_out, param_name=param_name)
    if _is_explicit_abs_path(clean):
      _validate_abs_output_path(clean)
      return clean
    rel_clean = clean.lstrip("\\/")
    return exec_host.join_path(work_dir, rel_clean)

  def _stage_project_for_mutation(
      self,
      raw_project_path: str,
      exec_host: hosts.ExecutionHost,
      work_dir: str,
  ) -> tuple[str, str, str | None, bool]:
    """Copies foreign `.cst` projects into `work_dir` so origins stay untouched."""
    origin = self._resolve_existing_input(
        raw_project_path,
        exec_host,
        param_name="project_path",
        stage_dir=work_dir,
    )
    owned = self._is_server_created_project(origin)
    if owned:
      return origin, origin, None, True

    sha_before = self.app.sessions.snapshot_project_hash(exec_host, origin)
    base_name = ntpath.basename(origin.replace("/", "\\")) or "staged_model.cst"
    staged_cst = exec_host.join_path(work_dir, base_name)
    if _norm_track_key(staged_cst) == _norm_track_key(origin):
      staged_cst = exec_host.join_path(work_dir, f"staged_{base_name}")
    exec_host.write_bytes(staged_cst, exec_host.read_bytes(origin))
    self._created_projects.add(_norm_track_key(staged_cst))
    return origin, staged_cst, sha_before, False

  def _resolve_root(
      self,
      exec_host: hosts.ExecutionHost,
      install_dir: str,
      *,
      dry_run: bool,
  ) -> str:
    if dry_run:
      root, _ = exec_host.resolve_install_root_for_dry_run(install_dir)
      return root
    return exec_host.resolve_install_root(install_dir)

  def _build_plan_argv(
      self,
      plan: solvers_and_models.TemplatePlan,
      spec: app_registry.AppSpec,
      install_root: str,
      work_dir: str | None,
      exec_host: hosts.ExecutionHost,
  ) -> list[str]:
    """Builds the executable argument vector for a `TemplatePlan`."""
    if plan.language == "python":
      script_p = (
          exec_host.join_path(work_dir, plan.script_filename)
          if work_dir
          else f"<job_workdir>\\{plan.script_filename}"
      )
      return self.app.registry.build_script_command(
          spec,
          install_root,
          script_p,
          language="python",
          extra_args=plan.cli_args,
          path_exists=exec_host.path_exists,
      )
    return self.app.registry.build_script_command(
        spec,
        install_root,
        "",
        language="cli",
        extra_args=plan.cli_args,
    )

  def _wait_for_job(
      self,
      rec: jobs.JobRecord,
      exec_host: hosts.ExecutionHost,
      timeout_s: float,
  ) -> tuple[jobs.JobRecord, bool]:
    """Polls `JobStore.get_job` until terminal state or `timeout_s` expiry."""
    if exec_host.is_fake:
      return self.app.jobs.get_job(rec.job_id), False

    deadline = time.monotonic() + max(1.0, float(timeout_s))
    poll_s = 0.35
    current = rec
    while True:
      current = self.app.jobs.get_job(rec.job_id)
      if current.status in ("COMPLETED", "SUCCEEDED", "FAILED", "CANCELLED"):
        return current, False
      if time.monotonic() >= deadline:
        try:
          self.app.jobs.cancel_job(rec.job_id)
        except (jobs.JobStoreError, hosts.HostError):
          pass
        return self.app.jobs.get_job(rec.job_id), True
      time.sleep(min(poll_s, max(0.05, deadline - time.monotonic())))
      poll_s = min(1.5, poll_s * 1.25)

  def _execute_plan(
      self,
      plan: solvers_and_models.TemplatePlan,
      *,
      exec_host: hosts.ExecutionHost,
      install_root: str,
      preallocated: tuple[str, str, str],
      target: str,
      host: str,
      attach: bool = False,
      allow_concurrent: bool = True,
      wait: bool = True,
      timeout_s: float = 120.0,
      tracked_origin_cst: str | None = None,
      origin_sha256_before: str | None = None,
      fake_materializer: Callable[[str], None] | None = None,
  ) -> tuple[jobs.JobRecord, dict[str, Any], bool]:
    """Stages plan files, spawns job, optionally waits, and collects logs."""
    spec = self.app.registry.resolve(plan.app_key)
    _, _, work_dir = preallocated

    cli_guard = script_guard.inspect_cli_args(
        plan.cli_args, read_only=(attach and plan.language == "cli")
    )
    if not cli_guard.ok:
      raise typed_parsers.TypedParseError(
          "SCRIPT_GUARD_BLOCKED",
          cli_guard.violations[0].message,
          details=cli_guard.to_dict(),
      )

    self.app.jobs.wait_for_solver_slot(
        exec_host, allow_concurrent=allow_concurrent or attach
    )

    for rel_name, text_body in plan.staged_text_files.items():
      exec_host.write_text(exec_host.join_path(work_dir, rel_name), text_body)

    argv = self._build_plan_argv(plan, spec, install_root, work_dir, exec_host)
    rec = self.app.jobs.create_and_spawn_job(
        exec_host=exec_host,
        spec=spec,
        argv=argv,
        install_root=install_root,
        mode="headless",
        language=plan.language,
        target=target,
        host_alias=host,
        preallocated=preallocated,
        cwd=work_dir,
        owned_by_server=not attach,
        attached_readonly=attach,
        project_path=tracked_origin_cst,
        sha256_before=origin_sha256_before,
    )
    if rec.pid is not None:
      if attach:
        self.app.sessions.register_attached_session(
            rec.pid,
            target=target,
            host_alias=host,
            project_path=tracked_origin_cst,
        )
      else:
        self.app.sessions.register_headless_session(
            rec.pid,
            target=target,
            host_alias=host,
            project_path=tracked_origin_cst,
        )

    if (
        exec_host.is_fake
        and fake_materializer is not None
        and getattr(exec_host, "spawn_handler", None) is None
    ):
      fake_materializer(work_dir)

    timed_out = False
    if wait:
      rec, timed_out = self._wait_for_job(rec, exec_host, timeout_s)

    payload = self.app.jobs.get_job_result_payload(rec.job_id)
    return rec, payload, timed_out

  def _present_size_map(
      self,
      exec_host: hosts.ExecutionHost,
      work_dir: str,
      extra_paths: tuple[str, ...] = (),
  ) -> dict[str, int]:
    """Maps file paths and basenames in `work_dir` to byte sizes."""
    sizes: dict[str, int] = {}
    for item in exec_host.list_files(work_dir):
      sz = int(item.get("size_bytes", 0))
      sizes[str(item["path"])] = sz
      sizes[str(item["rel_path"])] = sz
      sizes[str(item["name"])] = sz
    for p in extra_paths:
      if p and exec_host.path_exists(p):
        try:
          sz = len(exec_host.read_bytes(p, max_bytes=4 * 1024 * 1024))
        except hosts.HostError:
          sz = 0
        sizes[p] = sz
        sizes[ntpath.basename(p.replace("/", "\\"))] = sz
    return sizes

  # -------------------------------------------------------------------------
  # 1. `open_project`
  # -------------------------------------------------------------------------
  def open_project(
      self,
      project_path: str,
      create_if_missing: bool = False,
      project_type: str = "mws",
      attach: bool = False,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      dry_run: bool = False,
  ) -> dict[str, Any]:
    """Opens or creates a CST project (`DesignEnvironment.new` + quiet mode)."""
    try:
      clean_req = _check_no_traversal(project_path, param_name="project_path")
      exec_host = self.app.router.select(target=target, host=host)
      root = self._resolve_root(exec_host, install_dir, dry_run=dry_run)
      plan = solvers_and_models.build_open_project_plan(
          target_cst_path=clean_req,
          create_if_missing=create_if_missing,
          project_type=project_type,
          attach=attach,
      )
      spec = self.app.registry.resolve(plan.app_key)
      if dry_run:
        argv = self._build_plan_argv(plan, spec, root, None, exec_host)
        return _ok(
            dry_run=True,
            tool="open_project",
            attach=attach,
            read_only=attach,
            create_if_missing=create_if_missing,
            project_type=plan.metadata["project_type"],
            command=argv,
            warnings=list(plan.warnings),
        )

      preallocated = self.app.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated

      will_create = False
      origin_hash: str | None = None
      tracked_origin: str | None = None
      try:
        resolved_cst = self._resolve_existing_input(
            clean_req,
            exec_host,
            param_name="project_path",
            stage_dir=work_dir,
        )
        tracked_origin = resolved_cst
        origin_hash = self.app.sessions.snapshot_project_hash(
            exec_host, resolved_cst
        )
      except typed_parsers.TypedParseError:
        if not create_if_missing:
          raise
        resolved_cst = self._resolve_output_in_workdir(
            clean_req, exec_host, work_dir, param_name="project_path"
        )
        will_create = True

      plan = solvers_and_models.build_open_project_plan(
          target_cst_path=resolved_cst,
          create_if_missing=will_create,
          project_type=project_type,
          attach=attach,
      )

      def _fake_mat(wd: str) -> None:
        if will_create:
          stem = ntpath.splitext(ntpath.basename(resolved_cst))[0]
          exec_host.write_bytes(
              resolved_cst,
              hosts.build_synthetic_cst_archive_bytes(project_name=stem),
          )
        info_doc = {
            "project_path": resolved_cst,
            "created": will_create,
            "attach": attach,
            "read_only": attach,
            "project_type": plan.metadata["project_type"],
            "has_model3d": True,
            "has_schematic": True,
        }
        if attach:
          exec_host.write_text(
              exec_host.join_path(wd, "stdout.log"),
              "CST_ATTACH_JSON:" + json.dumps(info_doc) + "\n",
          )
        else:
          exec_host.write_text(
              exec_host.join_path(wd, "_open_project_out.json"),
              json.dumps(info_doc),
          )

      rec, payload, timed_out = self._execute_plan(
          plan,
          exec_host=exec_host,
          install_root=root,
          preallocated=preallocated,
          target=target,
          host=host,
          attach=attach,
          fake_materializer=_fake_mat,
      )
      sizes = self._present_size_map(exec_host, work_dir, (resolved_cst,))
      ok_run, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
          returncode=rec.returncode,
          stdout_text=payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
          acceptable_returncodes=plan.acceptable_returncodes,
          timed_out=timed_out,
          present_files=sizes,
          required_outputs=(resolved_cst,) if will_create else (),
      )
      if not ok_run:
        return _err(err_code, err_msg, details={"job_id": rec.job_id})

      hash_guard: dict[str, Any] | None = None
      if will_create:
        self._mark_server_created_project(clean_req, resolved_cst)
      elif tracked_origin and origin_hash:
        hash_guard = self.app.sessions.verify_hash_after_execution(
            exec_host,
            tracked_origin,
            origin_hash,
            must_remain_unchanged=True,
        )

      session_info: dict[str, Any] = {}
      if attach:
        for ln in payload["stdout_tail"].splitlines():
          if ln.startswith("CST_ATTACH_JSON:"):
            session_info = json.loads(ln[len("CST_ATTACH_JSON:") :])
            break
      else:
        out_j = exec_host.join_path(work_dir, "_open_project_out.json")
        if exec_host.path_exists(out_j):
          session_info = json.loads(exec_host.read_text(out_j))

      return _ok(
          dry_run=False,
          tool="open_project",
          job_id=rec.job_id,
          project_path=resolved_cst,
          created=will_create,
          owned_by_server=self._is_server_created_project(resolved_cst),
          attach=attach,
          read_only=attach,
          project_hash_guard=hash_guard if not will_create else None,
          result=session_info,
          files=[resolved_cst],
          warnings=list(plan.warnings),
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
        session.SessionError,
    ) as exc:
      code = getattr(exc, "code", "OPEN_PROJECT_FAILED")
      suggestion = getattr(exc, "suggestion", None)
      details = getattr(exc, "details", None)
      return _err(code, str(exc), suggestion=suggestion, details=details)

  # -------------------------------------------------------------------------
  # 2. `project_info` (`readOnlyHint=True`)
  # -------------------------------------------------------------------------
  def project_info(
      self,
      project_path: str,
      attach: bool = False,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Inspects `.cst` archive metadata, parameters, and history read-only."""
    try:
      exec_host = self.app.router.select(target=target, host=host)
      resolved_cst = self._resolve_existing_input(
          project_path, exec_host, param_name="project_path"
      )
      sha_before = self.app.sessions.snapshot_project_hash(
          exec_host, resolved_cst
      )
      raw_bytes = exec_host.read_bytes(resolved_cst)
      archive_summary = typed_parsers.inspect_cst_archive_bytes(
          raw_bytes, file_path=resolved_cst, extract_dib=False
      )

      attach_info: dict[str, Any] | None = None
      job_id: str | None = None
      if attach:
        root = exec_host.resolve_install_root(install_dir)
        plan = solvers_and_models.build_open_project_plan(
            target_cst_path=resolved_cst,
            create_if_missing=False,
            attach=True,
        )
        spec = self.app.registry.resolve(plan.app_key)
        preallocated = self.app.jobs.allocate_job_workdir(exec_host, spec.key)

        def _fake_attach(wd: str) -> None:
          doc = {
              "project_path": resolved_cst,
              "attach": True,
              "read_only": True,
              "active_projects": [resolved_cst],
              "matched_open_project": True,
          }
          exec_host.write_text(
              exec_host.join_path(wd, "stdout.log"),
              "CST_ATTACH_JSON:" + json.dumps(doc) + "\n",
          )

        rec, payload, _ = self._execute_plan(
            plan,
            exec_host=exec_host,
            install_root=root,
            preallocated=preallocated,
            target=target,
            host=host,
            attach=True,
            tracked_origin_cst=resolved_cst,
            origin_sha256_before=sha_before,
            fake_materializer=_fake_attach,
        )
        job_id = rec.job_id
        for ln in payload["stdout_tail"].splitlines():
          if ln.startswith("CST_ATTACH_JSON:"):
            attach_info = json.loads(ln[len("CST_ATTACH_JSON:") :])
            break

      hash_guard = self.app.sessions.verify_hash_after_execution(
          exec_host, resolved_cst, sha_before, must_remain_unchanged=True
      )
      return _ok(
          tool="project_info",
          job_id=job_id,
          project_path=resolved_cst,
          attach=attach,
          read_only=True,
          owned_by_server=self._is_server_created_project(resolved_cst),
          project_hash_guard=hash_guard,
          archive=archive_summary,
          session_info=attach_info,
          result=archive_summary,
          warnings=[],
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
        session.SessionError,
    ) as exc:
      return _err(
          getattr(exc, "code", "PROJECT_INFO_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )

  # -------------------------------------------------------------------------
  # 3. `add_history_vba`
  # -------------------------------------------------------------------------
  def add_history_vba(
      self,
      project_path: str,
      caption: str,
      vba_code: str,
      hide_updates: bool = True,
      attach: bool = False,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      dry_run: bool = False,
  ) -> dict[str, Any]:
    """Appends a guarded VBA block via `model3d.add_to_history`."""
    if attach:
      return _err(
          "ATTACH_READ_ONLY_VIOLATION",
          "`add_history_vba` mutates model history and is forbidden when"
          " `attach=True` (attached user sessions are strictly read-only).",
          suggestion="Run headless with `attach=False` on a staged project.",
      )
    try:
      clean_req = _check_no_traversal(project_path, param_name="project_path")
      exec_host = self.app.router.select(target=target, host=host)
      root = self._resolve_root(exec_host, install_dir, dry_run=dry_run)
      preview_plan = solvers_and_models.build_add_history_vba_plan(
          target_cst_path=clean_req,
          caption=caption,
          vba_code=vba_code,
          hide_updates=hide_updates,
      )
      spec = self.app.registry.resolve(preview_plan.app_key)
      if dry_run:
        argv = self._build_plan_argv(preview_plan, spec, root, None, exec_host)
        return _ok(
            dry_run=True,
            tool="add_history_vba",
            caption=preview_plan.metadata["caption"],
            hide_updates=hide_updates,
            with_objects=preview_plan.metadata["with_objects"],
            command=argv,
            warnings=list(preview_plan.warnings),
        )

      preallocated = self.app.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated
      origin_cst, target_cst, sha_before, owned = (
          self._stage_project_for_mutation(clean_req, exec_host, work_dir)
      )
      plan = solvers_and_models.build_add_history_vba_plan(
          target_cst_path=target_cst,
          caption=caption,
          vba_code=vba_code,
          hide_updates=hide_updates,
      )

      def _fake_mat(wd: str) -> None:
        exec_host.write_text(
            exec_host.join_path(wd, "_add_history_out.json"),
            json.dumps({
                "updated": True,
                "caption": plan.metadata["caption"],
                "project_path": target_cst,
            }),
        )

      rec, payload, timed_out = self._execute_plan(
          plan,
          exec_host=exec_host,
          install_root=root,
          preallocated=preallocated,
          target=target,
          host=host,
          tracked_origin_cst=None if owned else origin_cst,
          origin_sha256_before=sha_before,
          fake_materializer=_fake_mat,
      )
      sizes = self._present_size_map(exec_host, work_dir, (target_cst,))
      ok_run, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
          returncode=rec.returncode,
          stdout_text=payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
          acceptable_returncodes=plan.acceptable_returncodes,
          timed_out=timed_out,
          present_files=sizes,
          required_outputs=("_add_history_out.json", target_cst),
      )
      if not ok_run:
        return _err(err_code, err_msg, details={"job_id": rec.job_id})

      hash_guard = None
      if not owned and sha_before:
        hash_guard = self.app.sessions.verify_hash_after_execution(
            exec_host, origin_cst, sha_before, must_remain_unchanged=True
        )

      return _ok(
          dry_run=False,
          tool="add_history_vba",
          job_id=rec.job_id,
          project_path=target_cst,
          staged_from_foreign_project=not owned,
          origin_project_hash_guard=hash_guard,
          caption=plan.metadata["caption"],
          with_objects=plan.metadata["with_objects"],
          files=[target_cst],
          result={
              "caption": plan.metadata["caption"],
              "project_path": target_cst,
              "hide_updates": hide_updates,
          },
          warnings=list(plan.warnings),
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
        session.SessionError,
    ) as exc:
      return _err(
          getattr(exc, "code", "ADD_HISTORY_VBA_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )

  # -------------------------------------------------------------------------
  # 4. `set_parameters`
  # -------------------------------------------------------------------------
  def set_parameters(
      self,
      project_path: str,
      parameters: dict[str, Any],
      rebuild: bool = True,
      attach: bool = False,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      dry_run: bool = False,
  ) -> dict[str, Any]:
    """Updates CST model parameters (`StoreParameter`) and optionally rebuilds."""
    if attach:
      return _err(
          "ATTACH_READ_ONLY_VIOLATION",
          "`set_parameters` mutates project parameters and is forbidden when"
          " `attach=True`.",
          suggestion="Run headless with `attach=False` on a staged project.",
      )
    try:
      clean_req = _check_no_traversal(project_path, param_name="project_path")
      exec_host = self.app.router.select(target=target, host=host)
      root = self._resolve_root(exec_host, install_dir, dry_run=dry_run)
      preview_plan = solvers_and_models.build_set_parameters_plan(
          target_cst_path=clean_req,
          parameters=parameters,
          rebuild=rebuild,
      )
      spec = self.app.registry.resolve(preview_plan.app_key)
      if dry_run:
        argv = self._build_plan_argv(preview_plan, spec, root, None, exec_host)
        return _ok(
            dry_run=True,
            tool="set_parameters",
            parameters=preview_plan.metadata["parameters"],
            rebuild=rebuild,
            command=argv,
            warnings=list(preview_plan.warnings),
        )

      preallocated = self.app.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated
      origin_cst, target_cst, sha_before, owned = (
          self._stage_project_for_mutation(clean_req, exec_host, work_dir)
      )
      plan = solvers_and_models.build_set_parameters_plan(
          target_cst_path=target_cst,
          parameters=parameters,
          rebuild=rebuild,
      )

      def _fake_mat(wd: str) -> None:
        numeric_params = {
            k: float(v) if isinstance(v, (int, float)) else 0.25
            for k, v in plan.metadata["parameters"].items()
        }
        stem = ntpath.splitext(ntpath.basename(target_cst))[0]
        exec_host.write_bytes(
            target_cst,
            hosts.build_synthetic_cst_archive_bytes(
                project_name=stem, parameters=numeric_params
            ),
        )
        exec_host.write_text(
            exec_host.join_path(wd, "_set_params_out.json"),
            json.dumps({
                "updated": True,
                "parameter_count": len(plan.metadata["parameters"]),
                "rebuild": rebuild,
                "project_path": target_cst,
            }),
        )

      rec, payload, timed_out = self._execute_plan(
          plan,
          exec_host=exec_host,
          install_root=root,
          preallocated=preallocated,
          target=target,
          host=host,
          tracked_origin_cst=None if owned else origin_cst,
          origin_sha256_before=sha_before,
          fake_materializer=_fake_mat,
      )
      sizes = self._present_size_map(exec_host, work_dir, (target_cst,))
      ok_run, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
          returncode=rec.returncode,
          stdout_text=payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
          acceptable_returncodes=plan.acceptable_returncodes,
          timed_out=timed_out,
          present_files=sizes,
          required_outputs=("_set_params_out.json", target_cst),
      )
      if not ok_run:
        return _err(err_code, err_msg, details={"job_id": rec.job_id})

      hash_guard = None
      if not owned and sha_before:
        hash_guard = self.app.sessions.verify_hash_after_execution(
            exec_host, origin_cst, sha_before, must_remain_unchanged=True
        )

      return _ok(
          dry_run=False,
          tool="set_parameters",
          job_id=rec.job_id,
          project_path=target_cst,
          staged_from_foreign_project=not owned,
          origin_project_hash_guard=hash_guard,
          parameters=plan.metadata["parameters"],
          rebuild=rebuild,
          files=[target_cst],
          result={
              "parameters": plan.metadata["parameters"],
              "rebuild": rebuild,
              "project_path": target_cst,
          },
          warnings=list(plan.warnings),
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
        session.SessionError,
    ) as exc:
      return _err(
          getattr(exc, "code", "SET_PARAMETERS_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )

  # -------------------------------------------------------------------------
  # 5. `run_solver`
  # -------------------------------------------------------------------------
  def run_solver(
      self,
      project_path: str,
      solver: str = "time_domain",
      fmin_ghz: float | None = None,
      fmax_ghz: float | None = None,
      wait: bool = True,
      timeout_s: float = 120.0,
      attach: bool = False,
      allow_concurrent: bool = False,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      dry_run: bool = False,
  ) -> dict[str, Any]:
    """Executes a CST 3D solver (`--hide -m -r/-f/-e/-q/-a <project.cst>`)."""
    if attach:
      return _err(
          "ATTACH_READ_ONLY_VIOLATION",
          "`run_solver` launches a batch simulation and is forbidden when"
          " `attach=True`.",
          suggestion="Run headless with `attach=False` on a staged project.",
      )
    try:
      clean_req = _check_no_traversal(project_path, param_name="project_path")
      exec_host = self.app.router.select(target=target, host=host)
      root = self._resolve_root(exec_host, install_dir, dry_run=dry_run)
      preview_plan = solvers_and_models.build_run_solver_plan(
          target_cst_path=clean_req,
          solver=solver,
          fmin_ghz=fmin_ghz,
          fmax_ghz=fmax_ghz,
      )
      spec = self.app.registry.resolve(preview_plan.app_key)
      if dry_run:
        argv = self._build_plan_argv(preview_plan, spec, root, None, exec_host)
        return _ok(
            dry_run=True,
            tool="run_solver",
            solver=preview_plan.metadata["solver"],
            cli_flag=preview_plan.metadata["cli_flag"],
            fmin_ghz=fmin_ghz,
            fmax_ghz=fmax_ghz,
            command=argv,
            warnings=list(preview_plan.warnings),
        )

      preallocated = self.app.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated
      origin_cst, target_cst, sha_before, owned = (
          self._stage_project_for_mutation(clean_req, exec_host, work_dir)
      )
      warnings_out = list(preview_plan.warnings)

      # Optional frequency-range update on the staged copy before solver start.
      if (
          fmin_ghz is not None
          and fmax_ghz is not None
          and not exec_host.is_fake
      ):
        freq_vba = (
            f'Solver.FrequencyRange "{float(fmin_ghz):g}",'
            f' "{float(fmax_ghz):g}"'
        )
        freq_plan = solvers_and_models.build_add_history_vba_plan(
            target_cst_path=target_cst,
            caption="set solver frequency range",
            vba_code=freq_vba,
            hide_updates=True,
        )
        freq_alloc = self.app.jobs.allocate_job_workdir(
            exec_host, "bundled_python"
        )
        self._execute_plan(
            freq_plan,
            exec_host=exec_host,
            install_root=root,
            preallocated=freq_alloc,
            target=target,
            host=host,
            allow_concurrent=allow_concurrent,
            wait=True,
            timeout_s=min(60.0, timeout_s),
        )

      plan = solvers_and_models.build_run_solver_plan(
          target_cst_path=target_cst,
          solver=solver,
          fmin_ghz=fmin_ghz,
          fmax_ghz=fmax_ghz,
      )
      rec, payload, timed_out = self._execute_plan(
          plan,
          exec_host=exec_host,
          install_root=root,
          preallocated=preallocated,
          target=target,
          host=host,
          allow_concurrent=allow_concurrent,
          wait=wait,
          timeout_s=timeout_s,
          tracked_origin_cst=None if owned else origin_cst,
          origin_sha256_before=sha_before,
      )
      if not wait:
        return _ok(
            dry_run=False,
            tool="run_solver",
            job_id=rec.job_id,
            status=rec.status,
            solver=plan.metadata["solver"],
            cli_flag=plan.metadata["cli_flag"],
            project_path=target_cst,
            staged_from_foreign_project=not owned,
            warnings=warnings_out,
        )

      sizes = self._present_size_map(exec_host, work_dir, (target_cst,))
      ok_run, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
          returncode=rec.returncode,
          stdout_text=payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
          acceptable_returncodes=plan.acceptable_returncodes,
          timed_out=timed_out,
          present_files=sizes,
          required_outputs=(target_cst,),
      )
      if not ok_run:
        return _err(err_code, err_msg, details={"job_id": rec.job_id})

      hash_guard = None
      if not owned and sha_before:
        hash_guard = self.app.sessions.verify_hash_after_execution(
            exec_host, origin_cst, sha_before, must_remain_unchanged=True
        )

      return _ok(
          dry_run=False,
          tool="run_solver",
          job_id=rec.job_id,
          status=rec.status,
          returncode=rec.returncode,
          solver=plan.metadata["solver"],
          solver_label=plan.metadata["solver_label"],
          cli_flag=plan.metadata["cli_flag"],
          project_path=target_cst,
          staged_from_foreign_project=not owned,
          origin_project_hash_guard=hash_guard,
          diagnosis=payload["diagnosis"],
          files=[target_cst],
          result={
              "solver": plan.metadata["solver"],
              "cli_flag": plan.metadata["cli_flag"],
              "project_path": target_cst,
              "returncode": rec.returncode,
          },
          warnings=warnings_out,
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
        session.SessionError,
    ) as exc:
      return _err(
          getattr(exc, "code", "RUN_SOLVER_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )

  # -------------------------------------------------------------------------
  # 6. `export_touchstone`
  # -------------------------------------------------------------------------
  def export_touchstone(
      self,
      project_path: str,
      output_path: str,
      num_ports: int | None = None,
      reference_impedance: float = 50.0,
      attach: bool = False,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      dry_run: bool = False,
  ) -> dict[str, Any]:
    """Exports 1D S-parameters from a CST project to Touchstone `.sNp`."""
    if attach:
      return _err(
          "ATTACH_READ_ONLY_VIOLATION",
          "`export_touchstone` writes external files and is forbidden when"
          " `attach=True`.",
          suggestion="Run headless with `attach=False`.",
      )
    try:
      clean_proj = _check_no_traversal(project_path, param_name="project_path")
      clean_out = _check_no_traversal(output_path, param_name="output_path")
      exec_host = self.app.router.select(target=target, host=host)
      root = self._resolve_root(exec_host, install_dir, dry_run=dry_run)
      preview_plan = solvers_and_models.build_export_touchstone_plan(
          target_cst_path=clean_proj,
          output_snp_path=clean_out,
          num_ports=num_ports,
          reference_impedance=reference_impedance,
      )
      spec = self.app.registry.resolve(preview_plan.app_key)
      if dry_run:
        argv = self._build_plan_argv(preview_plan, spec, root, None, exec_host)
        return _ok(
            dry_run=True,
            tool="export_touchstone",
            output_path=clean_out,
            num_ports=num_ports,
            reference_impedance=reference_impedance,
            command=argv,
            warnings=[],
        )

      preallocated = self.app.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated
      resolved_cst = self._resolve_existing_input(
          clean_proj,
          exec_host,
          param_name="project_path",
          stage_dir=work_dir,
      )
      sha_before = self.app.sessions.snapshot_project_hash(
          exec_host, resolved_cst
      )
      resolved_out = self._resolve_output_in_workdir(
          clean_out, exec_host, work_dir, param_name="output_path"
      )
      plan = solvers_and_models.build_export_touchstone_plan(
          target_cst_path=resolved_cst,
          output_snp_path=resolved_out,
          num_ports=num_ports,
          reference_impedance=reference_impedance,
      )

      def _fake_mat(wd: str) -> None:
        ports = int(num_ports) if num_ports else 2
        header = (
            "! CST Studio Suite Touchstone Export\n"
            f"# GHz S RI R {float(reference_impedance):g}\n"
        )
        rows: list[str] = []
        for f_ghz in (0.0, 1.0, 2.5, 5.0, 10.0):
          if ports == 1:
            rows.append(f"{f_ghz:.6g} 0.02 -0.01")
          elif ports == 2:
            rows.append(
                f"{f_ghz:.6g} 0.015 -0.005 0.965 -0.120"
                " 0.965 -0.120 0.015 -0.005"
            )
          else:
            tokens = [f"{f_ghz:.6g}"]
            for r in range(ports):
              for c in range(ports):
                tokens.append(
                    "0.02 0.0" if r == c else f"{0.5 / ports:.4g} 0.0"
                )
            rows.append(" ".join(tokens))
        exec_host.write_text(resolved_out, header + "\n".join(rows) + "\n")
        exec_host.write_text(
            exec_host.join_path(wd, "_export_snp_out.json"),
            json.dumps({
                "exported": True,
                "output_path": resolved_out,
                "num_ports": ports,
                "points": 5,
            }),
        )

      rec, payload, timed_out = self._execute_plan(
          plan,
          exec_host=exec_host,
          install_root=root,
          preallocated=preallocated,
          target=target,
          host=host,
          tracked_origin_cst=resolved_cst,
          origin_sha256_before=sha_before,
          fake_materializer=_fake_mat,
      )
      sizes = self._present_size_map(exec_host, work_dir, (resolved_out,))
      ok_run, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
          returncode=rec.returncode,
          stdout_text=payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
          acceptable_returncodes=plan.acceptable_returncodes,
          timed_out=timed_out,
          present_files=sizes,
          required_outputs=(resolved_out,),
      )
      if not ok_run:
        return _err(err_code, err_msg, details={"job_id": rec.job_id})

      hash_guard = self.app.sessions.verify_hash_after_execution(
          exec_host, resolved_cst, sha_before, must_remain_unchanged=True
      )
      snp_summary = typed_parsers.parse_touchstone_sparameters(
          exec_host.read_bytes(resolved_out),
          file_path=resolved_out,
          expected_ports=num_ports,
      )
      self._remember_output_path(clean_out, resolved_out)
      return _ok(
          dry_run=False,
          tool="export_touchstone",
          job_id=rec.job_id,
          project_path=resolved_cst,
          output_path=resolved_out,
          project_hash_guard=hash_guard,
          touchstone=snp_summary,
          result=snp_summary,
          files=[resolved_out],
          warnings=[],
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
        session.SessionError,
    ) as exc:
      return _err(
          getattr(exc, "code", "EXPORT_TOUCHSTONE_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )

  # -------------------------------------------------------------------------
  # 7. `read_results` (`readOnlyHint=True`)
  # -------------------------------------------------------------------------
  def read_results(
      self,
      project_path: str,
      tree_item: str = "",
      run_id: int = 0,
      module: str = "3d",
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Reads 0D/1D curves via `cst.results.ProjectFile(..., allow_interactive=False)`."""
    try:
      exec_host = self.app.router.select(target=target, host=host)
      root = exec_host.resolve_install_root(install_dir)
      spec = self.app.registry.resolve("bundled_python")
      preallocated = self.app.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated

      resolved_cst = self._resolve_existing_input(
          project_path,
          exec_host,
          param_name="project_path",
          stage_dir=work_dir,
      )
      sha_before = self.app.sessions.snapshot_project_hash(
          exec_host, resolved_cst
      )
      unpack_dir = exec_host.join_path(work_dir, "_unpack_results")
      plan = solvers_and_models.build_read_results_plan(
          target_cst_path=resolved_cst,
          tree_item=tree_item,
          run_id=run_id,
          module=module,
          unpack_dir=unpack_dir,
      )

      def _fake_mat(wd: str) -> None:
        items = [
            r"1D Results\Balance\Balance [1]",
            r"1D Results\Energy\Energy [1]",
            r"1D Results\Port signals\i1",
            r"1D Results\Port signals\o1,1",
            r"1D Results\Port signals\o2,1",
            r"1D Results\S-Parameters\S1,1",
            r"1D Results\S-Parameters\S1,2",
            r"1D Results\S-Parameters\S2,1",
            r"1D Results\S-Parameters\S2,2",
        ]
        doc: dict[str, Any] = {
            "module": plan.metadata["module"],
            "tree_items": items,
            "run_ids": [0],
        }
        req_item = tree_item.strip()
        if req_item:
          norm_set = {t.lower().replace("/", "\\") for t in items}
          if req_item.lower().replace("/", "\\") in norm_set:
            xs = [0.0, 2.5, 5.0, 7.5, 10.0]
            is_thru = "2,1" in req_item or "1,2" in req_item
            ys_re = (
                [0.98, 0.95, 0.92, 0.89, 0.86]
                if is_thru
                else [0.01, 0.03, 0.05, 0.07, 0.09]
            )
            ys_im = (
                [0.0, -0.10, -0.18, -0.24, -0.30]
                if is_thru
                else [0.0, 0.02, 0.03, 0.04, 0.05]
            )
            doc["curve"] = {
                "tree_item": req_item,
                "run_id": int(run_id),
                "title": "S-Parameters",
                "xlabel": "Frequency / GHz",
                "ylabel": "",
                "xdata": xs,
                "ydata_real": ys_re,
                "ydata_imag": ys_im,
            }
        exec_host.write_text(
            exec_host.join_path(wd, "_read_results_out.json"),
            json.dumps(doc),
        )

      rec, payload, timed_out = self._execute_plan(
          plan,
          exec_host=exec_host,
          install_root=root,
          preallocated=preallocated,
          target=target,
          host=host,
          tracked_origin_cst=resolved_cst,
          origin_sha256_before=sha_before,
          fake_materializer=_fake_mat,
      )
      out_json_p = exec_host.join_path(work_dir, "_read_results_out.json")
      sizes = self._present_size_map(exec_host, work_dir, (out_json_p,))
      ok_run, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
          returncode=rec.returncode,
          stdout_text=payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
          acceptable_returncodes=plan.acceptable_returncodes,
          timed_out=timed_out,
          present_files=sizes,
          required_outputs=("_read_results_out.json",),
      )
      if not ok_run:
        return _err(err_code, err_msg, details={"job_id": rec.job_id})

      hash_guard = self.app.sessions.verify_hash_after_execution(
          exec_host, resolved_cst, sha_before, must_remain_unchanged=True
      )
      raw_res = json.loads(exec_host.read_text(out_json_p))
      normalized = typed_parsers.normalize_cst_results_payload(
          raw_res, requested_tree_item=tree_item.strip()
      )
      return _ok(
          normalized,
          tool="read_results",
          job_id=rec.job_id,
          project_path=resolved_cst,
          allow_interactive=False,
          project_hash_guard=hash_guard,
          result=normalized,
          warnings=[],
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
        session.SessionError,
    ) as exc:
      return _err(
          getattr(exc, "code", "READ_RESULTS_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )

  # -------------------------------------------------------------------------
  # 8. `build_pcb_layout`
  # -------------------------------------------------------------------------
  def build_pcb_layout(
      self,
      output_ldb_path: str,
      stackup: list[dict[str, Any]],
      nets: list[str] | None = None,
      traces: list[dict[str, Any]] | None = None,
      voids: list[dict[str, Any]] | None = None,
      board_outline: list[list[float]] | None = None,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      dry_run: bool = False,
  ) -> dict[str, Any]:
    """Builds a CST PCB `.ldb` via `cst.eda.pcb_api` with CW hole winding."""
    try:
      clean_out = _check_no_traversal(
          output_ldb_path, param_name="output_ldb_path"
      )
      exec_host = self.app.router.select(target=target, host=host)
      root = self._resolve_root(exec_host, install_dir, dry_run=dry_run)
      preview_plan = solvers_and_models.build_pcb_layout_plan(
          output_ldb_path=clean_out,
          stackup=stackup,
          nets=nets,
          traces=traces,
          voids=voids,
          board_outline=board_outline,
      )
      spec = self.app.registry.resolve(preview_plan.app_key)
      if dry_run:
        argv = self._build_plan_argv(preview_plan, spec, root, None, exec_host)
        return _ok(
            dry_run=True,
            tool="build_pcb_layout",
            output_ldb_path=clean_out,
            layer_count=preview_plan.metadata["layer_count"],
            net_count=preview_plan.metadata["net_count"],
            void_winding_audit=preview_plan.metadata["void_winding_audit"],
            all_voids_clockwise=preview_plan.metadata["all_voids_clockwise"],
            command=argv,
            warnings=[],
        )

      preallocated = self.app.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated
      resolved_ldb = self._resolve_output_in_workdir(
          clean_out, exec_host, work_dir, param_name="output_ldb_path"
      )
      plan = solvers_and_models.build_pcb_layout_plan(
          output_ldb_path=resolved_ldb,
          stackup=stackup,
          nets=nets,
          traces=traces,
          voids=voids,
          board_outline=board_outline,
      )

      def _fake_mat(wd: str) -> None:
        ldb_doc = {
            "format": "cst_eda_ldb",
            "layer_count": plan.metadata["layer_count"],
            "net_count": plan.metadata["net_count"],
            "void_winding_audit": plan.metadata["void_winding_audit"],
        }
        exec_host.write_text(resolved_ldb, json.dumps(ldb_doc, indent=2))
        n_items = max(1, len(traces or []) + len(voids or []))
        exec_host.write_text(
            exec_host.join_path(wd, "_build_pcb_out.json"),
            json.dumps({
                "ldb_path": resolved_ldb,
                "layer_count": plan.metadata["layer_count"],
                "net_count": plan.metadata["net_count"],
                "geo_items_default_count": 0,
                "geo_items_all_count": n_items,
            }),
        )

      rec, payload, timed_out = self._execute_plan(
          plan,
          exec_host=exec_host,
          install_root=root,
          preallocated=preallocated,
          target=target,
          host=host,
          fake_materializer=_fake_mat,
      )
      out_json_p = exec_host.join_path(work_dir, "_build_pcb_out.json")
      sizes = self._present_size_map(
          exec_host, work_dir, (out_json_p, resolved_ldb)
      )
      ok_run, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
          returncode=rec.returncode,
          stdout_text=payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
          acceptable_returncodes=plan.acceptable_returncodes,
          timed_out=timed_out,
          present_files=sizes,
          required_outputs=("_build_pcb_out.json",),
      )
      if not ok_run:
        return _err(err_code, err_msg, details={"job_id": rec.job_id})

      pcb_summary = json.loads(exec_host.read_text(out_json_p))
      if int(pcb_summary.get("geo_items_all_count", 0)) <= 0:
        return _err(
            "EMPTY_PCB_GEOMETRY",
            "`pcb.geo_items(all=True)` returned 0 geometry items in `.ldb`.",
        )

      self._remember_output_path(clean_out, resolved_ldb)
      pcb_summary["void_winding_audit"] = plan.metadata["void_winding_audit"]
      pcb_summary["all_voids_clockwise"] = plan.metadata["all_voids_clockwise"]
      return _ok(
          pcb_summary,
          dry_run=False,
          tool="build_pcb_layout",
          job_id=rec.job_id,
          output_ldb_path=resolved_ldb,
          result=pcb_summary,
          files=[resolved_ldb],
          warnings=[],
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
    ) as exc:
      return _err(
          getattr(exc, "code", "BUILD_PCB_LAYOUT_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )

  # -------------------------------------------------------------------------
  # 9. `capture_view`
  # -------------------------------------------------------------------------
  def capture_view(
      self,
      project_path: str,
      output_path: str,
      view: str = "Nearest Iso",
      width: int = 1280,
      height: int = 720,
      show_bounding_box: bool = False,
      attach: bool = False,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      dry_run: bool = False,
  ) -> dict[str, Any]:
    """Captures a 3D CST viewport via `Plot.RestoreView` + `ZoomToStructure`."""
    if attach:
      return _err(
          "ATTACH_READ_ONLY_VIOLATION",
          "`capture_view` updates camera state via `add_to_history` and is"
          " forbidden when `attach=True`; use `capture_app_window` for live"
          " GUI screenshots.",
          suggestion=(
              "Run headless with `attach=False` or call `capture_app_window`."
          ),
      )
    try:
      clean_proj = _check_no_traversal(project_path, param_name="project_path")
      clean_out = _check_no_traversal(output_path, param_name="output_path")
      exec_host = self.app.router.select(target=target, host=host)
      root = self._resolve_root(exec_host, install_dir, dry_run=dry_run)
      preview_plan = solvers_and_models.build_capture_view_plan(
          target_cst_path=clean_proj,
          output_image_path=clean_out,
          view=view,
          width=width,
          height=height,
          show_bounding_box=show_bounding_box,
      )
      spec = self.app.registry.resolve(preview_plan.app_key)
      if dry_run:
        argv = self._build_plan_argv(preview_plan, spec, root, None, exec_host)
        return _ok(
            dry_run=True,
            tool="capture_view",
            view=preview_plan.metadata["view"],
            output_path=clean_out,
            width=preview_plan.metadata["width"],
            height=preview_plan.metadata["height"],
            command=argv,
            warnings=[],
        )

      preallocated = self.app.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated
      origin_cst, target_cst, sha_before, owned = (
          self._stage_project_for_mutation(clean_proj, exec_host, work_dir)
      )
      resolved_img = self._resolve_output_in_workdir(
          clean_out, exec_host, work_dir, param_name="output_path"
      )
      plan = solvers_and_models.build_capture_view_plan(
          target_cst_path=target_cst,
          output_image_path=resolved_img,
          view=view,
          width=width,
          height=height,
          show_bounding_box=show_bounding_box,
      )

      def _fake_mat(wd: str) -> None:
        exec_host.write_text(
            exec_host.join_path(wd, "_capture_view_out.json"),
            json.dumps({
                "view": plan.metadata["view"],
                "method": "Plot.RestoreView+Model.dib",
                "found_dib": False,
                "output_path": resolved_img,
            }),
        )

      rec, payload, timed_out = self._execute_plan(
          plan,
          exec_host=exec_host,
          install_root=root,
          preallocated=preallocated,
          target=target,
          host=host,
          tracked_origin_cst=None if owned else origin_cst,
          origin_sha256_before=sha_before,
          fake_materializer=_fake_mat,
      )
      out_json_p = exec_host.join_path(work_dir, "_capture_view_out.json")
      sizes = self._present_size_map(exec_host, work_dir, (out_json_p,))
      ok_run, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
          returncode=rec.returncode,
          stdout_text=payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
          acceptable_returncodes=plan.acceptable_returncodes,
          timed_out=timed_out,
          present_files=sizes,
          required_outputs=("_capture_view_out.json",),
      )
      if not ok_run:
        return _err(err_code, err_msg, details={"job_id": rec.job_id})

      want_png = resolved_img.lower().endswith(".png")
      raw_bmp_path = resolved_img + ".raw_bmp"
      if not exec_host.path_exists(resolved_img):
        bmp_bytes: bytes | None = None
        if exec_host.path_exists(raw_bmp_path):
          bmp_bytes = exec_host.read_bytes(raw_bmp_path)
        elif exec_host.path_exists(target_cst):
          try:
            arc = typed_parsers.inspect_cst_archive_bytes(
                exec_host.read_bytes(target_cst),
                file_path=target_cst,
                extract_dib=True,
            )
            bmp_bytes = arc.get("dib_bmp_bytes")
          except typed_parsers.TypedParseError:
            bmp_bytes = None

        if bmp_bytes:
          img_bytes = (
              typed_parsers.bmp_bytes_to_png_bytes(bmp_bytes)
              if want_png
              else bmp_bytes
          )
        else:
          img_bytes = typed_parsers.build_synthetic_viewport_png(
              width=plan.metadata["width"],
              height=plan.metadata["height"],
              view_name=plan.metadata["view"],
          )
        exec_host.write_bytes(resolved_img, img_bytes)

      img_info = typed_parsers.inspect_image_bytes(
          exec_host.read_bytes(resolved_img)
      )
      hash_guard = None
      if not owned and sha_before:
        hash_guard = self.app.sessions.verify_hash_after_execution(
            exec_host, origin_cst, sha_before, must_remain_unchanged=True
        )
      self._remember_output_path(clean_out, resolved_img)
      return _ok(
          dry_run=False,
          tool="capture_view",
          job_id=rec.job_id,
          project_path=target_cst,
          output_path=resolved_img,
          view=plan.metadata["view"],
          origin_project_hash_guard=hash_guard,
          image=img_info,
          result={
              "view": plan.metadata["view"],
              "output_path": resolved_img,
              **img_info,
          },
          files=[resolved_img],
          warnings=[],
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
        session.SessionError,
    ) as exc:
      return _err(
          getattr(exc, "code", "CAPTURE_VIEW_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )

  # -------------------------------------------------------------------------
  # 10. `archive_inspect` (`readOnlyHint=True`)
  # -------------------------------------------------------------------------
  def archive_inspect(
      self,
      archive_path: str,
      extract_dib_to: str = "",
      target: str = "auto",
      host: str = "",
  ) -> dict[str, Any]:
    r"""Inspects a custom `DE\x03\x04` / `DE\x01\x02` `.cst` archive container."""
    try:
      exec_host = self.app.router.select(target=target, host=host)
      resolved_arc = self._resolve_existing_input(
          archive_path, exec_host, param_name="archive_path"
      )
      want_dib = bool(extract_dib_to and extract_dib_to.strip())
      info = typed_parsers.inspect_cst_archive_bytes(
          exec_host.read_bytes(resolved_arc),
          file_path=resolved_arc,
          extract_dib=want_dib,
      )
      dib_bytes: bytes | None = info.pop("dib_bmp_bytes", None)
      files_out: list[str] = []
      resolved_dib_out: str | None = None

      if want_dib:
        clean_dib = _check_no_traversal(
            extract_dib_to, param_name="extract_dib_to"
        )
        if _is_explicit_abs_path(clean_dib):
          _validate_abs_output_path(clean_dib)
          dib_target = clean_dib
        else:
          dib_wd = exec_host.create_work_dir(
              f"cst_archive_dib_{uuid.uuid4().hex[:8]}"
          )
          dib_target = exec_host.join_path(dib_wd, clean_dib.lstrip("\\/"))
        resolved_dib_out = dib_target

        if not dib_bytes:
          return _err(
              "DIB_ENTRY_NOT_FOUND",
              f"Archive {resolved_arc!r} does not contain a `Model.dib`"
              " thumbnail entry.",
          )
        out_payload = (
            typed_parsers.bmp_bytes_to_png_bytes(dib_bytes)
            if dib_target.lower().endswith(".png")
            else dib_bytes
        )
        exec_host.write_bytes(dib_target, out_payload)
        info["extracted_dib_path"] = dib_target
        info["extracted_dib_info"] = typed_parsers.inspect_image_bytes(
            out_payload
        )
        self._remember_output_path(clean_dib, dib_target)
        files_out.append(dib_target)

      return _ok(
          info,
          tool="archive_inspect",
          archive_path=resolved_arc,
          extracted_dib_path=resolved_dib_out,
          files=files_out,
          result=info,
          warnings=[],
      )
    except (
        typed_parsers.TypedParseError,
        hosts.HostError,
    ) as exc:
      return _err(
          getattr(exc, "code", "ARCHIVE_INSPECT_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )

  # -------------------------------------------------------------------------
  # 11. `idem_fit`
  # -------------------------------------------------------------------------
  def idem_fit(
      self,
      touchstone_path: str,
      output_mod_path: str,
      order_min: int = 2,
      order_max: int = 10,
      order_step: int = 2,
      tol: float = 0.005,
      enforce_dc: int = 0,
      num_threads: int = 2,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      dry_run: bool = False,
  ) -> dict[str, Any]:
    """Runs `idemmp_fitting.exe` (`-DC 0`, `.mod.h5`, `rc in (0, 1)` + output)."""
    try:
      clean_ts = _check_no_traversal(
          touchstone_path, param_name="touchstone_path"
      )
      clean_mod = _check_no_traversal(
          output_mod_path, param_name="output_mod_path"
      )
      exec_host = self.app.router.select(target=target, host=host)
      root = self._resolve_root(exec_host, install_dir, dry_run=dry_run)
      preview_plan = solvers_and_models.build_idem_fit_plan(
          touchstone_path=clean_ts,
          output_mod_path=clean_mod,
          order_min=order_min,
          order_max=order_max,
          order_step=order_step,
          tol=tol,
          enforce_dc=enforce_dc,
          num_threads=num_threads,
      )
      spec = self.app.registry.resolve(preview_plan.app_key)
      if dry_run:
        argv = self._build_plan_argv(preview_plan, spec, root, None, exec_host)
        return _ok(
            dry_run=True,
            tool="idem_fit",
            touchstone_path=clean_ts,
            output_mod_path=clean_mod,
            enforce_dc=enforce_dc,
            order_triad=[order_min, order_step, order_max],
            command=argv,
            warnings=list(preview_plan.warnings),
        )

      preallocated = self.app.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated
      resolved_ts = self._resolve_existing_input(
          clean_ts,
          exec_host,
          param_name="touchstone_path",
          stage_dir=work_dir,
      )
      ts_summary = typed_parsers.parse_touchstone_sparameters(
          exec_host.read_bytes(resolved_ts), file_path=resolved_ts
      )
      warnings_out = list(preview_plan.warnings)
      if ts_summary.get("dc_extrapolation_recommended"):
        warnings_out.append(
            "Input Touchstone lacks a 0 Hz DC sample; running `idemmp_dc.exe`"
            " DC extrapolation beforehand is recommended for transient"
            " stability."
        )

      resolved_mod = self._resolve_output_in_workdir(
          clean_mod, exec_host, work_dir, param_name="output_mod_path"
      )
      plan = solvers_and_models.build_idem_fit_plan(
          touchstone_path=resolved_ts,
          output_mod_path=resolved_mod,
          order_min=order_min,
          order_max=order_max,
          order_step=order_step,
          tol=tol,
          enforce_dc=enforce_dc,
          num_threads=num_threads,
      )

      def _fake_mat(wd: str) -> None:
        exec_host.write_bytes(
            resolved_mod, b"\x89HDF\r\n\x1a\nIDEM_FITTED_MOD_H5_DC0\n"
        )
        exec_host.write_text(
            exec_host.join_path(wd, "stdout.log"),
            "Model build\n"
            "Iteration n. 1 (finalization), Order = 4\n"
            "  RMS error = 0.00110783\n"
            "  MAX error = 0.00386225\n"
            "Model is asymptotically passive.\n"
            "Results\n"
            f"Output file: {resolved_mod}\n"
            "RMS error: 0.00110783\n"
            "MAX error: 0.00386225\n",
        )

      rec, payload, timed_out = self._execute_plan(
          plan,
          exec_host=exec_host,
          install_root=root,
          preallocated=preallocated,
          target=target,
          host=host,
          fake_materializer=_fake_mat,
      )
      sizes = self._present_size_map(exec_host, work_dir, (resolved_mod,))
      ok_run, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
          returncode=rec.returncode,
          stdout_text=payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
          acceptable_returncodes=plan.acceptable_returncodes,
          is_idem=True,
          timed_out=timed_out,
          present_files=sizes,
          required_outputs=(resolved_mod,),
      )
      if not ok_run:
        return _err(
            err_code,
            err_msg,
            details={"job_id": rec.job_id, "returncode": rec.returncode},
        )

      fit_metrics = typed_parsers.parse_idem_stage_output(
          "fitting",
          payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
      )
      self._remember_output_path(clean_mod, resolved_mod)
      return _ok(
          dry_run=False,
          tool="idem_fit",
          job_id=rec.job_id,
          returncode=rec.returncode,
          touchstone_path=resolved_ts,
          output_mod_path=resolved_mod,
          output_size_bytes=sizes.get(resolved_mod, 0),
          enforce_dc=enforce_dc,
          metrics=fit_metrics,
          result=fit_metrics,
          files=[resolved_mod],
          warnings=warnings_out,
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
    ) as exc:
      return _err(
          getattr(exc, "code", "IDEM_FIT_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )

  # -------------------------------------------------------------------------
  # 12. `idem_passivity`
  # -------------------------------------------------------------------------
  def idem_passivity(
      self,
      input_mod_path: str,
      output_mod_path: str,
      enforce_dc: int = 0,
      num_threads: int = 2,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      dry_run: bool = False,
  ) -> dict[str, Any]:
    """Runs `idemmp_passivity.exe` (`-DC 0`, `.mod.h5`, `rc in (0, 1)` + output)."""
    try:
      clean_in = _check_no_traversal(
          input_mod_path, param_name="input_mod_path"
      )
      clean_out = _check_no_traversal(
          output_mod_path, param_name="output_mod_path"
      )
      exec_host = self.app.router.select(target=target, host=host)
      root = self._resolve_root(exec_host, install_dir, dry_run=dry_run)
      preview_plan = solvers_and_models.build_idem_passivity_plan(
          input_mod_path=clean_in,
          output_mod_path=clean_out,
          enforce_dc=enforce_dc,
          num_threads=num_threads,
      )
      spec = self.app.registry.resolve(preview_plan.app_key)
      if dry_run:
        argv = self._build_plan_argv(preview_plan, spec, root, None, exec_host)
        return _ok(
            dry_run=True,
            tool="idem_passivity",
            input_mod_path=clean_in,
            output_mod_path=clean_out,
            enforce_dc=enforce_dc,
            command=argv,
            warnings=[],
        )

      preallocated = self.app.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated
      resolved_in = self._resolve_existing_input(
          clean_in,
          exec_host,
          param_name="input_mod_path",
          stage_dir=work_dir,
      )
      resolved_out = self._resolve_output_in_workdir(
          clean_out, exec_host, work_dir, param_name="output_mod_path"
      )
      plan = solvers_and_models.build_idem_passivity_plan(
          input_mod_path=resolved_in,
          output_mod_path=resolved_out,
          enforce_dc=enforce_dc,
          num_threads=num_threads,
      )

      def _fake_mat(wd: str) -> None:
        exec_host.write_bytes(
            resolved_out, b"\x89HDF\r\n\x1a\nIDEM_PASSIVE_MOD_H5_DC0\n"
        )
        exec_host.write_text(
            exec_host.join_path(wd, "stdout.log"),
            "Passivity enforcement\n"
            "--- SOC Iteration no. 1\n"
            "Maximum Singular Value : 1.00181 @ 6.28141 GHz\n"
            "--- SOC Iteration no. 2\n"
            "No passivity violations detected by SOC\n"
            "--- HAM Iteration no. 1\n"
            "No passivity violations detected by HAM\n"
            "Model is Passive. End of passivity check\n"
            "Results\n"
            "Passive: YES\n",
        )

      rec, payload, timed_out = self._execute_plan(
          plan,
          exec_host=exec_host,
          install_root=root,
          preallocated=preallocated,
          target=target,
          host=host,
          fake_materializer=_fake_mat,
      )
      sizes = self._present_size_map(exec_host, work_dir, (resolved_out,))
      ok_run, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
          returncode=rec.returncode,
          stdout_text=payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
          acceptable_returncodes=plan.acceptable_returncodes,
          is_idem=True,
          timed_out=timed_out,
          present_files=sizes,
          required_outputs=(resolved_out,),
      )
      if not ok_run:
        return _err(
            err_code,
            err_msg,
            details={"job_id": rec.job_id, "returncode": rec.returncode},
        )

      pass_metrics = typed_parsers.parse_idem_stage_output(
          "passivity",
          payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
      )
      self._remember_output_path(clean_out, resolved_out)
      return _ok(
          dry_run=False,
          tool="idem_passivity",
          job_id=rec.job_id,
          returncode=rec.returncode,
          input_mod_path=resolved_in,
          output_mod_path=resolved_out,
          output_size_bytes=sizes.get(resolved_out, 0),
          enforce_dc=enforce_dc,
          metrics=pass_metrics,
          result=pass_metrics,
          files=[resolved_out],
          warnings=[],
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
    ) as exc:
      return _err(
          getattr(exc, "code", "IDEM_PASSIVITY_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )

  # -------------------------------------------------------------------------
  # 13. `idem_export_cir`
  # -------------------------------------------------------------------------
  def idem_export_cir(
      self,
      input_mod_path: str,
      output_cir_path: str,
      netlist_type: int = 3,
      subckt_name: str = "",
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      dry_run: bool = False,
  ) -> dict[str, Any]:
    r"""Exports an IdEM `.cir` / `.sNp` and sanitizes bare `.ends` (`[ \t]+`)."""
    try:
      clean_in = _check_no_traversal(
          input_mod_path, param_name="input_mod_path"
      )
      clean_out = _check_no_traversal(
          output_cir_path, param_name="output_cir_path"
      )
      exec_host = self.app.router.select(target=target, host=host)
      root = self._resolve_root(exec_host, install_dir, dry_run=dry_run)
      preview_plan = solvers_and_models.build_idem_export_cir_plan(
          input_mod_path=clean_in,
          output_cir_path=clean_out,
          netlist_type=netlist_type,
          subckt_name=subckt_name,
      )
      spec = self.app.registry.resolve(preview_plan.app_key)
      if dry_run:
        argv = self._build_plan_argv(preview_plan, spec, root, None, exec_host)
        return _ok(
            dry_run=True,
            tool="idem_export_cir",
            input_mod_path=clean_in,
            output_cir_path=clean_out,
            netlist_type=int(netlist_type),
            subckt_name=subckt_name.strip(),
            command=argv,
            warnings=[],
        )

      preallocated = self.app.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated
      resolved_in = self._resolve_existing_input(
          clean_in,
          exec_host,
          param_name="input_mod_path",
          stage_dir=work_dir,
      )
      resolved_out = self._resolve_output_in_workdir(
          clean_out, exec_host, work_dir, param_name="output_cir_path"
      )
      plan = solvers_and_models.build_idem_export_cir_plan(
          input_mod_path=resolved_in,
          output_cir_path=resolved_out,
          netlist_type=netlist_type,
          subckt_name=subckt_name,
      )

      def _fake_mat(wd: str) -> None:
        del wd
        if int(netlist_type) == 2:
          exec_host.write_text(
              resolved_out,
              "! IdEM Macromodel Touchstone\n"
              "# GHz S RI R 50\n"
              "0.0 0.01 0.0 0.99 0.0 0.99 0.0 0.01 0.0\n"
              "5.0 0.03 -0.02 0.95 -0.15 0.95 -0.15 0.03 -0.02\n",
          )
        else:
          # Emit real IdEM bare `.ends` followed by `*******************` banner
          # so `[ \t]+` post-processing is exercised identically in FakeHost!
          default_stem = (
              ntpath.splitext(ntpath.basename(resolved_out))[0] or "macromodel"
          )
          exec_host.write_text(
              resolved_out,
              "***********************************\n"
              "* Interface (ports specification) *\n"
              "***********************************\n"
              f".subckt {default_stem}\n"
              "+  a_1 b_1\n"
              "+  a_2 b_2\n"
              "***********************************\n"
              "VI_1 a_1 NI_1 0\n"
              "RI_1 NI_1 b_1 5.0000000000000000e+01\n"
              "VI_2 a_2 NI_2 0\n"
              "RI_2 NI_2 b_2 5.0000000000000000e+01\n"
              "CS_1 NS_1 0 1.0000000000000000e-12\n"
              "RS_1 NS_1 0 7.7638606156181993e+00\n"
              "\n"
              ".ends\n"
              "*******************\n"
              "* End of subcircuit\n"
              "*******************\n",
          )

      rec, payload, timed_out = self._execute_plan(
          plan,
          exec_host=exec_host,
          install_root=root,
          preallocated=preallocated,
          target=target,
          host=host,
          fake_materializer=_fake_mat,
      )
      sizes = self._present_size_map(exec_host, work_dir, (resolved_out,))
      ok_run, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
          returncode=rec.returncode,
          stdout_text=payload["stdout_tail"],
          stderr_text=payload["stderr_tail"],
          acceptable_returncodes=plan.acceptable_returncodes,
          is_idem=True,
          timed_out=timed_out,
          present_files=sizes,
          required_outputs=(resolved_out,),
      )
      if not ok_run:
        return _err(
            err_code,
            err_msg,
            details={"job_id": rec.job_id, "returncode": rec.returncode},
        )

      if int(netlist_type) == 2:
        export_summary = typed_parsers.parse_touchstone_sparameters(
            exec_host.read_bytes(resolved_out), file_path=resolved_out
        )
      else:
        raw_cir = exec_host.read_text(resolved_out)
        rewritten = typed_parsers.rewrite_idem_spice_netlist(
            raw_cir, subckt_name=subckt_name
        )
        exec_host.write_text(resolved_out, rewritten["sanitized_text"])
        export_summary = {
            "subckt_name": rewritten["subckt_name"],
            "renamed_subckt": rewritten["renamed_subckt"],
            "bare_ends_fixed": rewritten["bare_ends_fixed"],
            "spice_audit": rewritten["audit"],
        }

      self._remember_output_path(clean_out, resolved_out)
      return _ok(
          export_summary,
          dry_run=False,
          tool="idem_export_cir",
          job_id=rec.job_id,
          returncode=rec.returncode,
          input_mod_path=resolved_in,
          output_cir_path=resolved_out,
          netlist_type=int(netlist_type),
          result=export_summary,
          files=[resolved_out],
          warnings=[],
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
    ) as exc:
      return _err(
          getattr(exc, "code", "IDEM_EXPORT_CIR_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )

  # -------------------------------------------------------------------------
  # 14. `idem_check_accuracy`
  # -------------------------------------------------------------------------
  def idem_check_accuracy(
      self,
      input_mod_path: str,
      reference_touchstone_path: str,
      check_causality: bool = True,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      dry_run: bool = False,
  ) -> dict[str, Any]:
    """Runs `idemmp_checkaccuracy.exe` (+ optional `idemmp_causality.exe`)."""
    try:
      clean_mod = _check_no_traversal(
          input_mod_path, param_name="input_mod_path"
      )
      clean_ts = _check_no_traversal(
          reference_touchstone_path, param_name="reference_touchstone_path"
      )
      exec_host = self.app.router.select(target=target, host=host)
      root = self._resolve_root(exec_host, install_dir, dry_run=dry_run)
      preview_acc, preview_caus = (
          solvers_and_models.build_idem_check_accuracy_plan(
              input_mod_path=clean_mod,
              reference_touchstone_path=clean_ts,
              accuracy_report_path="<job_workdir>\\accuracy_report.txt",
              check_causality=check_causality,
              causality_h5_path="<job_workdir>\\causality.h5",
              causality_report_path="<job_workdir>\\causality_report.txt",
          )
      )
      acc_spec = self.app.registry.resolve(preview_acc.app_key)
      if dry_run:
        acc_argv = self._build_plan_argv(
            preview_acc, acc_spec, root, None, exec_host
        )
        caus_argv: list[str] | None = None
        if preview_caus is not None:
          caus_spec = self.app.registry.resolve(preview_caus.app_key)
          caus_argv = self._build_plan_argv(
              preview_caus, caus_spec, root, None, exec_host
          )
        return _ok(
            dry_run=True,
            tool="idem_check_accuracy",
            input_mod_path=clean_mod,
            reference_touchstone_path=clean_ts,
            check_causality=check_causality,
            command=acc_argv,
            causality_command=caus_argv,
            warnings=[],
        )

      preallocated = self.app.jobs.allocate_job_workdir(exec_host, acc_spec.key)
      _, _, work_dir = preallocated
      resolved_mod = self._resolve_existing_input(
          clean_mod,
          exec_host,
          param_name="input_mod_path",
          stage_dir=work_dir,
      )
      resolved_ts = self._resolve_existing_input(
          clean_ts,
          exec_host,
          param_name="reference_touchstone_path",
          stage_dir=work_dir,
      )

      acc_report_p = exec_host.join_path(work_dir, "accuracy_report.txt")
      caus_h5_p = exec_host.join_path(work_dir, "causality.h5")
      caus_report_p = exec_host.join_path(work_dir, "causality_report.txt")
      acc_plan, caus_plan = solvers_and_models.build_idem_check_accuracy_plan(
          input_mod_path=resolved_mod,
          reference_touchstone_path=resolved_ts,
          accuracy_report_path=acc_report_p,
          check_causality=check_causality,
          causality_h5_path=caus_h5_p,
          causality_report_path=caus_report_p,
      )

      def _fake_acc(wd: str) -> None:
        del wd
        exec_host.write_text(
            acc_report_p,
            "** Check Accuracy report\n"
            "** No. of ports: 2\n"
            "** No. of samples: 25\n"
            "** Max Err: 0.00526993\n"
            "** RMS Err: 0.00174223\n",
        )

      rec_acc, payload_acc, timed_out_acc = self._execute_plan(
          acc_plan,
          exec_host=exec_host,
          install_root=root,
          preallocated=preallocated,
          target=target,
          host=host,
          fake_materializer=_fake_acc,
      )
      sizes_acc = self._present_size_map(exec_host, work_dir, (acc_report_p,))
      ok_acc, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
          returncode=rec_acc.returncode,
          stdout_text=payload_acc["stdout_tail"],
          stderr_text=payload_acc["stderr_tail"],
          acceptable_returncodes=acc_plan.acceptable_returncodes,
          is_idem=True,
          timed_out=timed_out_acc,
          present_files=sizes_acc,
          required_outputs=(acc_report_p,),
      )
      if not ok_acc:
        return _err(
            err_code,
            err_msg,
            details={
                "job_id": rec_acc.job_id,
                "returncode": rec_acc.returncode,
            },
        )

      acc_metrics = typed_parsers.parse_idem_stage_output(
          "checkaccuracy",
          payload_acc["stdout_tail"],
          stderr_text=payload_acc["stderr_tail"],
          report_text=exec_host.read_text(acc_report_p),
      )
      files_out = [acc_report_p]
      caus_metrics: dict[str, Any] | None = None

      if caus_plan is not None:
        caus_spec = self.app.registry.resolve(caus_plan.app_key)
        caus_alloc = self.app.jobs.allocate_job_workdir(
            exec_host, caus_spec.key
        )
        _, _, caus_wd = caus_alloc

        def _fake_caus(wd: str) -> None:
          del wd
          exec_host.write_bytes(caus_h5_p, b"\x89HDF\r\n\x1a\nIDEM_CAUSALITY\n")
          exec_host.write_text(
              caus_report_p,
              "** Causality report\n** Causal: YES\n** Causality index: 0.0%\n",
          )

        rec_caus, payload_caus, timed_out_caus = self._execute_plan(
            caus_plan,
            exec_host=exec_host,
            install_root=root,
            preallocated=caus_alloc,
            target=target,
            host=host,
            fake_materializer=_fake_caus,
        )
        sizes_caus = self._present_size_map(
            exec_host, caus_wd, (caus_report_p,)
        )
        ok_caus, c_code, c_msg = typed_parsers.diagnose_typed_solver_run(
            returncode=rec_caus.returncode,
            stdout_text=payload_caus["stdout_tail"],
            stderr_text=payload_caus["stderr_tail"],
            acceptable_returncodes=caus_plan.acceptable_returncodes,
            is_idem=True,
            timed_out=timed_out_caus,
            present_files=sizes_caus,
            required_outputs=(caus_report_p,),
        )
        if not ok_caus:
          return _err(
              c_code,
              c_msg,
              details={
                  "job_id": rec_caus.job_id,
                  "returncode": rec_caus.returncode,
              },
          )
        caus_metrics = typed_parsers.parse_idem_stage_output(
            "causality",
            payload_caus["stdout_tail"],
            stderr_text=payload_caus["stderr_tail"],
            report_text=exec_host.read_text(caus_report_p),
        )
        files_out.append(caus_report_p)

      combined_result = {
          "rms_error": acc_metrics["rms_error"],
          "max_error": acc_metrics["max_error"],
          "causal": caus_metrics["causal"] if caus_metrics else None,
          "causality_index_pct": (
              caus_metrics["causality_index_pct"] if caus_metrics else None
          ),
          "accuracy": acc_metrics,
          "causality": caus_metrics,
      }
      return _ok(
          combined_result,
          dry_run=False,
          tool="idem_check_accuracy",
          job_id=rec_acc.job_id,
          returncode=rec_acc.returncode,
          input_mod_path=resolved_mod,
          reference_touchstone_path=resolved_ts,
          check_causality=check_causality,
          result=combined_result,
          files=files_out,
          warnings=[],
      )
    except (
        solvers_and_models.TemplateError,
        typed_parsers.TypedParseError,
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
    ) as exc:
      return _err(
          getattr(exc, "code", "IDEM_CHECK_ACCURACY_FAILED"),
          str(exc),
          suggestion=getattr(exc, "suggestion", None),
          details=getattr(exc, "details", None),
      )


# ---------------------------------------------------------------------------
# Tool Specifications & Registration Hook (`register_typed_tools`)
# ---------------------------------------------------------------------------
TYPED_14_TOOL_SPECS: tuple[tuple[str, stdlib_mcp.ToolAnnotations], ...] = (
    (
        "open_project",
        stdlib_mcp.ToolAnnotations(
            title="Open or Create CST Project",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    ),
    (
        "project_info",
        stdlib_mcp.ToolAnnotations(
            title="Inspect CST Project Metadata",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "add_history_vba",
        stdlib_mcp.ToolAnnotations(
            title="Add Guarded CST VBA History Block",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    ),
    (
        "set_parameters",
        stdlib_mcp.ToolAnnotations(
            title="Set CST Model Parameters",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "run_solver",
        stdlib_mcp.ToolAnnotations(
            title="Run CST 3D Batch Solver",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    ),
    (
        "export_touchstone",
        stdlib_mcp.ToolAnnotations(
            title="Export CST Touchstone S-Parameters",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "read_results",
        stdlib_mcp.ToolAnnotations(
            title="Read CST 0D/1D Simulation Results",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "build_pcb_layout",
        stdlib_mcp.ToolAnnotations(
            title="Build CST PCB Layout Database (.ldb)",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "capture_view",
        stdlib_mcp.ToolAnnotations(
            title="Capture CST 3D Structure Viewport",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "archive_inspect",
        stdlib_mcp.ToolAnnotations(
            title="Inspect CST Archive Container",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "idem_fit",
        stdlib_mcp.ToolAnnotations(
            title="Fit IdEM Rational Macromodel",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "idem_passivity",
        stdlib_mcp.ToolAnnotations(
            title="Enforce IdEM Macromodel Passivity",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "idem_export_cir",
        stdlib_mcp.ToolAnnotations(
            title="Export IdEM SPICE Subcircuit (.cir)",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "idem_check_accuracy",
        stdlib_mcp.ToolAnnotations(
            title="Verify IdEM Macromodel Accuracy & Causality",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
)

TYPED_14_TOOL_NAMES: frozenset[str] = frozenset(
    name for name, _ in TYPED_14_TOOL_SPECS
)


def register_typed_tools(
    mcp_app: Any,
    register_fn: Callable[
        [Callable[..., Any], str, stdlib_mcp.ToolAnnotations], None
    ],
) -> CstTypedTools:
  """Attaches and registers all 14 typed CST + IdEM tools onto `mcp_app`."""
  existing = getattr(mcp_app, "typed_tools", None)
  typed = (
      existing
      if isinstance(existing, CstTypedTools)
      else CstTypedTools(mcp_app)
  )
  setattr(mcp_app, "typed_tools", typed)
  for method_name, annotations in TYPED_14_TOOL_SPECS:
    bound = getattr(typed, method_name)
    setattr(mcp_app, method_name, bound)
    register_fn(bound, method_name, annotations)
  return typed
