"""Core `cst-simulation` MCP server implementation (`server.py`).

Binds the 16 core CST Studio Suite MCP tools (`search_cst_api`,
`get_cst_api_detail`, `recommend_control_path`, `describe_environment`,
`check_license`, `list_jobs`,
`get_job_status`, `get_job_result`, `cancel_job`, `fetch_job_files`,
`parse_result`, `list_apps`, `launch_app`, `run_app_script`,
`capture_app_window`, `close_app`) plus an optional extension hook for typed
solver tools (`typed_tools.py` in CL-C3) onto both `FastMCP` (when `mcp` is
installed) and zero-dependency `StdlibMcpServer`.
"""

from __future__ import annotations

from collections.abc import Callable
import importlib
import os
import pathlib
import sys
from typing import Any

if __package__:
  from . import app_registry  # pylint: disable=g-import-not-at-top
  from . import hosts  # pylint: disable=g-import-not-at-top
  from . import jobs  # pylint: disable=g-import-not-at-top
  from . import knowledge  # pylint: disable=g-import-not-at-top
  from . import parsers  # pylint: disable=g-import-not-at-top
  from . import script_guard  # pylint: disable=g-import-not-at-top
  from . import session  # pylint: disable=g-import-not-at-top
  from . import stdlib_mcp  # pylint: disable=g-import-not-at-top
else:
  import app_registry  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import hosts  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import jobs  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import knowledge  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import script_guard  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import session  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import stdlib_mcp  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

SERVER_NAME = "cst-simulation"
SERVER_VERSION = "1.0.0"
SERVER_INSTRUCTIONS = (
    "Control CST Studio Suite and IdEM locally on Windows (with read-only"
    " API/archive/result inspection and dry-run previews on Linux): 14 Start"
    " Menu apps (11 operable + 3 L1 admin_detect_only), headless"
    " cst.interface.DesignEnvironment with set_quiet_mode(True) (never pass"
    " --hide to Python DesignEnvironment.new), strict read-only attach=True"
    " with .cst SHA-256 verification, static VBA/Python/SPICE/CLI script"
    " guard, lmstat-verified seat checks, and tokenized job tracking."
)


def log_stderr(msg: str) -> None:
  """Logs diagnostics strictly to `stderr` so `stdout` stays pure JSON-RPC."""
  sys.stderr.write(f"[{SERVER_NAME}] {msg}\n")
  sys.stderr.flush()


def _err(
    code: str,
    message: str,
    *,
    suggestion: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds a standard `ok=False` MCP error dictionary."""
  err_obj: dict[str, Any] = {
      "code": code,
      "message": message,
  }
  if suggestion:
    err_obj["suggestion"] = suggestion
  if details:
    err_obj["details"] = details
  out: dict[str, Any] = {
      "ok": False,
      "error": err_obj,
      "error_code": code,
      "message": message,
  }
  if suggestion:
    out["suggestion"] = suggestion
  if details:
    out["details"] = details
  return out


def _ok(**fields: Any) -> dict[str, Any]:
  return {"ok": True, **fields}


class CstSimulationMcpApp:
  """Stateful core service backing the 16 `cst-simulation` MCP tools."""

  def __init__(
      self,
      *,
      host: hosts.ExecutionHost | None = None,
      fake_mode: bool | None = None,
      store_dir: pathlib.Path | None = None,
      apps_json_path: pathlib.Path | None = None,
      control_paths_json: pathlib.Path | None = None,
  ) -> None:
    self.registry = app_registry.AppRegistry(apps_json_path)
    self.knowledge = knowledge.CstKnowledgeIndex(
        control_paths_json=control_paths_json
    )
    self.router = hosts.HostRouter(default_host=host, fake_mode=fake_mode)
    self.jobs = jobs.JobStore(self.router, store_dir=store_dir)
    self.sessions = session.CstSessionManager(self.router)

  # -------------------------------------------------------------------------
  # 1-2. Discovery & Control Routing (`readOnlyHint=True`)
  # -------------------------------------------------------------------------
  def search_cst_api(
      self,
      query: str = "",
      layer: str | None = None,
      solver: str | None = None,
      verified: str | None = None,
      module: str | None = None,
      limit: int = knowledge.DEFAULT_LIMIT,
      include_stats: bool = False,
  ) -> dict[str, Any]:
    """Searches CST Studio Suite VBA, Python (`cst.*`), IdEM, and CLI APIs.

    `query` may be empty when `layer`, `solver`, `verified`, or `module` is
    set (filter browsing). Filters accept the aliases of
    `scripts/query_cst_api.py` (e.g. `layer="python"`, `solver="t_solver"`).
    `limit` must be 1..50. `include_stats=True` adds catalog `counts_by_*`.
    """
    try:
      res = self.knowledge.search_api(
          query,
          layer=layer,
          solver=solver,
          verified=verified,
          module=module,
          limit=limit,
          include_stats=include_stats,
      )
      return _ok(**res)
    except knowledge.KnowledgeError as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)

  def get_cst_api_detail(
      self,
      ids: list[str] | str,
      max_members: int = 200,
  ) -> dict[str, Any]:
    """Hydrates full untruncated CST API details for 1..20 catalog IDs.

    Accepts a single ID string or a list of 1..20 `row_id`, `card_id`, or
    `family_id` values from `search_cst_api` (`max_members` in `1..500`,
    default `200`).
    """
    try:
      res = self.knowledge.get_api_detail(ids, max_members=max_members)
      return _ok(**res)
    except knowledge.KnowledgeError as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)

  def recommend_control_path(
      self,
      task: str,
      solver: str | None = None,
      app: str | None = None,
      os_name: str | None = None,
  ) -> dict[str, Any]:
    """Recommends the safest CST / IdEM automation route and platform rules."""
    try:
      res = self.knowledge.recommend_control_path(
          task, solver=solver, app=app, os_name=os_name
      )
      return _ok(**res)
    except knowledge.KnowledgeError as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)

  # -------------------------------------------------------------------------
  # 3-4. Environment & License Preflight (`readOnlyHint=True`)
  # -------------------------------------------------------------------------
  def describe_environment(
      self,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Probes host transport, CST install roots, and bundled Python."""
    try:
      exec_host = self.router.select(target=target, host=host)
      env_info = exec_host.describe_environment(install_dir=install_dir)
      return _ok(target=target, **env_info)
    except hosts.HostError as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)

  def check_license(
      self,
      target: str = "auto",
      host: str = "",
      feature: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Checks FlexNet license seats via `lmutil lmstat` (truthful `verified_seats`)."""
    try:
      exec_host = self.router.select(target=target, host=host)
      lic = exec_host.check_license(feature=feature, install_dir=install_dir)
      if lic.get("error_code") == "license_unreachable":
        return _err(
            "license_unreachable",
            str(lic.get("message") or "License server unreachable."),
            suggestion=str(lic.get("remediation") or "") or None,
            details={"target": target, **lic},
        )
      return _ok(target=target, **lic)
    except hosts.HostError as exc:
      return _err(
          exc.code,
          exc.message,
          suggestion=exc.suggestion,
          details=exc.details,
      )

  # -------------------------------------------------------------------------
  # 5-9. Async Job Management & Artifact Retrieval
  # -------------------------------------------------------------------------
  def list_jobs(
      self, status: str | None = None, limit: int = 25
  ) -> dict[str, Any]:
    """Lists MCP-tracked CST batch and GUI jobs, optionally filtered by status."""
    try:
      records = self.jobs.list_jobs(status=status, limit=limit)
      return _ok(count=len(records), jobs=[r.to_dict() for r in records])
    except jobs.JobStoreError as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)

  def get_job_status(self, job_id: str) -> dict[str, Any]:
    """Polls live execution state and exit code for a tracked CST `job_id`."""
    try:
      rec = self.jobs.get_job(job_id)
      return _ok(job=rec.to_dict(), status=rec.status)
    except (jobs.JobStoreError, hosts.HostError) as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)

  def get_job_result(
      self, job_id: str, tail_bytes: int = 32768
  ) -> dict[str, Any]:
    """Returns stdout/stderr tails, output artifacts, and solver diagnostics."""
    try:
      payload = self.jobs.get_job_result_payload(job_id, tail_bytes=tail_bytes)
      return _ok(**payload)
    except (jobs.JobStoreError, hosts.HostError) as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)

  def cancel_job(self, job_id: str) -> dict[str, Any]:
    """Cancels an MCP-owned CST job after verifying `.cst_mcp_token`."""
    try:
      rec = self.jobs.cancel_job(job_id)
      return _ok(
          cancelled=rec.status == "CANCELLED",
          job_id=rec.job_id,
          status=rec.status,
          pid=rec.pid,
          job=rec.to_dict(),
      )
    except (jobs.JobStoreError, hosts.HostError) as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)

  def fetch_job_files(
      self,
      job_id: str,
      dest_dir: str | None = None,
      pattern: str = "*",
      output_dir: str | None = None,
      patterns: list[str] | None = None,
  ) -> dict[str, Any]:
    """Downloads output artifacts from a CST job workdir to local storage."""
    try:
      effective_dest = dest_dir if dest_dir else output_dir
      effective_pat = patterns[0] if patterns else pattern
      res = self.jobs.fetch_job_files(
          job_id, dest_dir=effective_dest, pattern=effective_pat
      )
      return _ok(**res)
    except (jobs.JobStoreError, hosts.HostError) as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)

  # -------------------------------------------------------------------------
  # 10. Deterministic Result Parser (`readOnlyHint=True`)
  # -------------------------------------------------------------------------
  def parse_result(
      self,
      path: str,
      kind: str = "auto",
      target: str = "auto",
      host: str = "",
  ) -> dict[str, Any]:
    r"""Parses Touchstone, `DE\x03\x04` `.cst` archive, SPICE `.cir`, or IdEM log."""
    if not path or not path.strip():
      return _err("EMPTY_PATH", "Parameter `path` must not be empty.")
    clean_path = path.strip()
    local_p = pathlib.Path(clean_path)
    try:
      if local_p.is_file():
        raw = local_p.read_bytes()
      else:
        exec_host = self.router.select(target=target, host=host)
        raw = exec_host.read_bytes(clean_path)
      parsed = parsers.parse_result_payload(
          raw, file_path=clean_path, kind=kind
      )
      return _ok(**parsed)
    except (parsers.ParserError, hosts.HostError, OSError) as exc:
      code = getattr(exc, "code", "PARSE_FAILED")
      suggestion = getattr(exc, "suggestion", None)
      return _err(code, str(exc), suggestion=suggestion)

  # -------------------------------------------------------------------------
  # 11-15. Generic CST Application Catalog & Execution
  # -------------------------------------------------------------------------
  def list_apps(
      self,
      category: str | None = None,
      batch_capable: bool | None = None,
      include_companions: bool = False,
  ) -> dict[str, Any]:
    """Lists the 14 CST Studio Suite Start Menu apps (11 operable + 3 Admin L1)."""
    try:
      items = self.registry.list_apps(
          category=category,
          batch_only=batch_capable,
          include_companions=include_companions,
      )
      return _ok(
          count=len(items),
          apps=[a.to_public_dict() for a in items],
      )
    except app_registry.AppRegistryError as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)

  def launch_app(
      self,
      app: str,
      mode: str = "headless",
      args: list[str] | None = None,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      allow_concurrent: bool = True,
      dry_run: bool = False,
  ) -> dict[str, Any]:
    """Launches one of the 11 operable CST apps (refuses `admin_detect_only`)."""
    extra_args = list(args or ())
    guard = script_guard.inspect_cli_args(extra_args)
    if not guard.ok:
      return _err(
          "SCRIPT_GUARD_BLOCKED",
          "CLI arguments rejected by `script_guard`.",
          details=guard.to_dict(),
      )

    try:
      spec = self.registry.resolve(app)
      if spec.admin_detect_only:
        return _err(
            "ADMIN_DETECT_ONLY",
            f"{spec.name!r} ({spec.slug}) is marked `admin_detect_only` (L1"
            " metadata detection only) and must never be launched.",
            suggestion=(
                "Use `list_apps(category='Admin')` to inspect metadata without"
                " launching administrative tools."
            ),
        )

      exec_host = self.router.select(target=target, host=host)
      norm_mode = mode.strip().lower()

      if dry_run:
        root, root_found = exec_host.resolve_install_root_for_dry_run(
            install_dir
        )
        preview_macro: str | None = None
        if (
            norm_mode in ("batch", "headless")
            and spec.exe_rel.lower().endswith(
                "cst design environment_amd64.exe"
            )
            and not extra_args
        ):
          preview_macro = r"<job_workdir>\_cst_batch_probe.bas"
        argv = self.registry.build_launch_command(
            spec,
            root,
            mode=mode,
            extra_args=extra_args,
            batch_probe_macro_path=preview_macro,
            path_exists=exec_host.path_exists if root_found else None,
        )
        return _ok(
            dry_run=True,
            app=spec.to_public_dict(root),
            mode=mode,
            os_family=exec_host.os_family,
            install_root_discovered=root_found,
            cwd=spec.resolve_cwd(root, fallback_cwd="<job_workdir>"),
            extra_env=dict(spec.extra_env),
            command=argv,
            guard=guard.to_dict(),
        )

      root = exec_host.resolve_install_root(install_dir)

      foreign = self.jobs.wait_for_solver_slot(
          exec_host, allow_concurrent=allow_concurrent
      )
      preallocated = self.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated
      probe_macro_path: str | None = None
      if (
          norm_mode in ("batch", "headless")
          and spec.exe_rel.lower().endswith("cst design environment_amd64.exe")
          and not extra_args
      ):
        probe_macro_path = exec_host.join_path(work_dir, "_cst_batch_probe.bas")
        exec_host.write_text(
            probe_macro_path,
            "Option Explicit\nSub Main()\n  Quit\nEnd Sub\n",
        )

      argv = self.registry.build_launch_command(
          spec,
          root,
          mode=mode,
          extra_args=extra_args,
          batch_probe_macro_path=probe_macro_path,
          path_exists=exec_host.path_exists,
      )
      rec = self.jobs.create_and_spawn_job(
          exec_host=exec_host,
          spec=spec,
          argv=argv,
          install_root=root,
          mode=mode,
          language="cli",
          target=target,
          host_alias=host,
          preallocated=preallocated,
          notes=([f"foreign_solver_pids_seen={foreign}"] if foreign else []),
      )
      if rec.pid is not None:
        self.sessions.register_headless_session(
            rec.pid, target=target, host_alias=host
        )
      return _ok(
          dry_run=False,
          pid=rec.pid,
          child_pid=rec.child_pid,
          job=rec.to_dict(),
      )
    except (
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
    ) as exc:
      err_details = exc.details if isinstance(exc, hosts.HostError) else None
      return _err(
          exc.code,
          exc.message,
          suggestion=exc.suggestion,
          details=err_details,
      )

  def run_app_script(
      self,
      app: str,
      script: str,
      language: str = "python",
      args: list[str] | None = None,
      project_path: str | None = None,
      attach: bool = False,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      allow_concurrent: bool = True,
      queue_timeout: float = 0.0,
      dry_run: bool = False,
  ) -> dict[str, Any]:
    """Validates and executes a Python, VBA, SPICE, or CLI script against CST."""
    extra_args = list(args or ())
    lang_norm = language.strip().lower()

    try:
      spec = self.registry.resolve(app)
      if spec.admin_detect_only:
        return _err(
            "ADMIN_DETECT_ONLY",
            f"{spec.name!r} ({spec.slug}) is marked `admin_detect_only` and"
            " refuses script execution.",
        )
      exec_host = self.router.select(target=target, host=host)
      if dry_run:
        root, root_found = exec_host.resolve_install_root_for_dry_run(
            install_dir
        )
      else:
        root = exec_host.resolve_install_root(install_dir)
        root_found = True
    except (app_registry.AppRegistryError, hosts.HostError) as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)

    guard = self.sessions.validate_session_script(
        script,
        language=lang_norm,
        work_dir=None,
        attach=attach,
    )
    if not guard.ok:
      err_code = "SCRIPT_GUARD_BLOCKED"
      if any(
          v.rule_id == "ATTACH_READ_ONLY_VIOLATION" for v in guard.violations
      ):
        err_code = "ATTACH_READ_ONLY_VIOLATION"
      return _err(
          err_code,
          f"Script rejected by `script_guard` ({guard.violations[0].rule_id}):"
          f" {guard.violations[0].message}",
          details=guard.to_dict(),
      )

    cli_guard = script_guard.inspect_cli_args(extra_args, read_only=attach)
    if not cli_guard.ok:
      return _err(
          "SCRIPT_GUARD_BLOCKED",
          "CLI `args` rejected by `script_guard`.",
          details=cli_guard.to_dict(),
      )

    ext_map = {
        "python": ".py",
        "vba": ".bas",
        "bas": ".bas",
        "mcs": ".bas",
        "saxbasic": ".bas",
        "spice": ".cir",
        "netlist": ".cir",
        "cir": ".cir",
        "cli": ".args",
    }
    ext = ext_map.get(lang_norm, ".txt")

    if dry_run:
      preview_script_path = f"<job_workdir>\\user_script{ext}"
      try:
        argv = self.registry.build_script_command(
            spec,
            root,
            preview_script_path,
            language=lang_norm,
            extra_args=(
                [t for t in script.split() if t] + extra_args
                if lang_norm == "cli"
                else extra_args
            ),
            project_path=project_path,
            path_exists=exec_host.path_exists if root_found else None,
        )
      except app_registry.AppRegistryError as exc:
        return _err(exc.code, exc.message, suggestion=exc.suggestion)
      return _ok(
          dry_run=True,
          attach=attach,
          read_only=attach,
          app=spec.to_public_dict(root),
          language=lang_norm,
          install_root_discovered=root_found,
          command=argv,
          guard=guard.to_dict(),
      )

    try:
      sha256_before = self.sessions.snapshot_project_hash(
          exec_host, project_path
      )
      busy = self.jobs.wait_for_solver_slot(
          exec_host,
          allow_concurrent=allow_concurrent or attach,
          queue_timeout=queue_timeout,
      )
      preallocated = self.jobs.allocate_job_workdir(exec_host, spec.key)
      _, _, work_dir = preallocated

      scoped_guard = self.sessions.validate_session_script(
          script,
          language=lang_norm,
          work_dir=work_dir,
          attach=attach,
      )
      if not scoped_guard.ok:
        return _err(
            "SCRIPT_GUARD_BLOCKED",
            scoped_guard.violations[0].message,
            details=scoped_guard.to_dict(),
        )

      script_path = exec_host.join_path(work_dir, f"user_script{ext}")
      if lang_norm == "python":
        wrapped_py = session.wrap_python_de_script(script, attach=attach)
        exec_host.write_text(script_path, wrapped_py)
      elif lang_norm in ("vba", "bas", "mcs", "saxbasic"):
        wrapped_vba = session.wrap_standalone_vba_macro(
            script,
            # `project_path` is passed via CLI flags in build_script_command.
            project_path=None,
            ensure_quit=not attach,
        )
        exec_host.write_text(script_path, wrapped_vba)
      elif lang_norm != "cli":
        exec_host.write_text(script_path, script)

      cli_tokens = (
          [t for t in script.split() if t] + extra_args
          if lang_norm == "cli"
          else extra_args
      )
      argv = self.registry.build_script_command(
          spec,
          root,
          script_path,
          language=lang_norm,
          extra_args=cli_tokens,
          project_path=project_path,
          path_exists=exec_host.path_exists,
      )
      rec = self.jobs.create_and_spawn_job(
          exec_host=exec_host,
          spec=spec,
          argv=argv,
          install_root=root,
          mode="headless",
          language=lang_norm,
          target=target,
          host_alias=host,
          preallocated=preallocated,
          owned_by_server=not attach,
          attached_readonly=attach,
          project_path=project_path,
          sha256_before=sha256_before,
          notes=[f"busy_pids_at_launch={busy}"] if busy else [],
      )
      if rec.pid is not None:
        if attach:
          self.sessions.register_attached_session(
              rec.pid,
              target=target,
              host_alias=host,
              project_path=project_path,
          )
        else:
          self.sessions.register_headless_session(
              rec.pid,
              target=target,
              host_alias=host,
              project_path=project_path,
          )

      hash_guard = self.sessions.verify_hash_after_execution(
          exec_host,
          project_path,
          sha256_before,
          must_remain_unchanged=attach,
      )
      return _ok(
          dry_run=False,
          attach=attach,
          read_only=attach,
          job=rec.to_dict(),
          guard=scoped_guard.to_dict(),
          project_hash_guard=hash_guard,
      )
    except (
        app_registry.AppRegistryError,
        hosts.HostError,
        jobs.JobStoreError,
        session.SessionError,
    ) as exc:
      err_details = exc.details if isinstance(exc, hosts.HostError) else None
      return _err(
          exc.code,
          exc.message,
          suggestion=exc.suggestion,
          details=err_details,
      )

  def capture_app_window(
      self,
      app: str,
      pid: int | None = None,
      window_title: str = "",
      dismiss_license_warning: bool = True,
      target: str = "auto",
      host: str = "",
  ) -> dict[str, Any]:
    """Captures a CST Session 1 GUI window and dismisses `'CST License Expiring'` via `WM_CLOSE`."""
    try:
      spec = self.registry.resolve(app)
      if spec.admin_detect_only:
        return _err(
            "ADMIN_DETECT_ONLY",
            f"{spec.name!r} ({spec.slug}) is marked `admin_detect_only` and is"
            " never launched for GUI capture.",
        )
      exec_host = self.router.select(target=target, host=host)
      rec = self.jobs.find_active_app_record(spec) if pid is None else None
      resolved_pid = pid if pid is not None else (rec.pid if rec else None)
      child_pid = rec.child_pid if rec else None

      if resolved_pid is None:
        if exec_host.is_fake:
          resolved_pid = 41001
        else:
          return _err(
              "APP_NOT_RUNNING",
              f"No active MCP-launched window tracked for {spec.name!r}.",
              suggestion=(
                  "Launch the app first via `launch_app(...,"
                  " mode='gui_session1')` or pass an explicit `pid`."
              ),
          )

      cap = exec_host.capture_window(
          resolved_pid,
          child_pid=child_pid,
          expected_title=window_title or spec.name,
          dismiss_license_warning=dismiss_license_warning,
      )
      return _ok(app=spec.name, slug=spec.slug, **cap)
    except (app_registry.AppRegistryError, hosts.HostError) as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)

  def close_app(
      self,
      app: str,
      pid: int,
      attach: bool = False,
  ) -> dict[str, Any]:
    """Closes an MCP-launched CST PID; refuses `attach=True` or foreign user PIDs."""
    try:
      spec = self.registry.resolve(app)
      if attach or self.sessions.is_attached_pid(pid):
        return _err(
            "ATTACHED_SESSION_PROTECTED",
            f"Refusing to close PID {pid}: attached CST sessions are strictly"
            " read-only and belong to the user.",
            suggestion=(
                "Only server-spawned (`attach=False`) CST processes may be"
                " closed via `close_app`."
            ),
        )
      res = self.jobs.close_owned_app(pid, expected_spec=spec, attach=attach)
      return _ok(**res)
    except (
        app_registry.AppRegistryError,
        jobs.JobStoreError,
        hosts.HostError,
    ) as exc:
      return _err(exc.code, exc.message, suggestion=exc.suggestion)


# ---------------------------------------------------------------------------
# Tool registration onto `StdlibMcpServer` and `FastMCP`
# ---------------------------------------------------------------------------
_CORE_TOOL_SPECS: tuple[tuple[str, stdlib_mcp.ToolAnnotations], ...] = (
    (
        "search_cst_api",
        stdlib_mcp.ToolAnnotations(
            title="Search CST Studio Suite APIs",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "get_cst_api_detail",
        stdlib_mcp.ToolAnnotations(
            title="Get CST Studio Suite API Detail",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "recommend_control_path",
        stdlib_mcp.ToolAnnotations(
            title="Recommend CST Control Path",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "describe_environment",
        stdlib_mcp.ToolAnnotations(
            title="Describe CST Environment",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
    ),
    (
        "check_license",
        stdlib_mcp.ToolAnnotations(
            title="Check CST FlexNet Licenses",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
    ),
    (
        "list_jobs",
        stdlib_mcp.ToolAnnotations(
            title="List CST Jobs",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "get_job_status",
        stdlib_mcp.ToolAnnotations(
            title="Get CST Job Status",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "get_job_result",
        stdlib_mcp.ToolAnnotations(
            title="Get CST Job Result",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "cancel_job",
        stdlib_mcp.ToolAnnotations(
            title="Cancel Owned CST Job",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "fetch_job_files",
        stdlib_mcp.ToolAnnotations(
            title="Fetch CST Job Artifacts",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "parse_result",
        stdlib_mcp.ToolAnnotations(
            title="Parse CST / IdEM Result Artifact",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "list_apps",
        stdlib_mcp.ToolAnnotations(
            title="List CST Studio Suite Applications",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "launch_app",
        stdlib_mcp.ToolAnnotations(
            title="Launch Operable CST Application",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True,
        ),
    ),
    (
        "run_app_script",
        stdlib_mcp.ToolAnnotations(
            title="Run Guarded CST Application Script",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True,
        ),
    ),
    (
        "capture_app_window",
        stdlib_mcp.ToolAnnotations(
            title="Capture CST Session 1 Window",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    ),
    (
        "close_app",
        stdlib_mcp.ToolAnnotations(
            title="Close Owned CST Application",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
)


def _load_optional_typed_tools() -> Any | None:
  """Loads optional `typed_tools.py` (or `solvers.py`) extension when present."""
  for mod_stem in ("typed_tools", "solvers"):
    try:
      if __package__:
        return importlib.import_module(f"{__package__}.{mod_stem}")
      cand = pathlib.Path(os.path.abspath(__file__)).parent / f"{mod_stem}.py"
      if cand.is_file():
        return importlib.import_module(mod_stem)
    except ImportError:
      continue
  return None


def create_stdlib_server(
    app: CstSimulationMcpApp | None = None,
) -> stdlib_mcp.StdlibMcpServer:
  """Builds a ready-to-serve `StdlibMcpServer` with all core (+ typed) tools."""
  mcp_app = app or CstSimulationMcpApp()
  srv = stdlib_mcp.StdlibMcpServer(
      name=SERVER_NAME,
      version=SERVER_VERSION,
      instructions=SERVER_INSTRUCTIONS,
  )
  for method_name, annotations in _CORE_TOOL_SPECS:
    bound = getattr(mcp_app, method_name)
    srv.add_tool(bound, name=method_name, annotations=annotations)

  typed_mod = _load_optional_typed_tools()
  if typed_mod is not None and hasattr(typed_mod, "register_typed_tools"):
    typed_mod.register_typed_tools(
        mcp_app,
        lambda fn, name, ann: srv.add_tool(fn, name=name, annotations=ann),
    )
  return srv


def create_fastmcp_server(app: CstSimulationMcpApp | None = None) -> Any:
  """Builds a `FastMCP` server instance when the `mcp` package is installed."""
  fastmcp_mod = importlib.import_module("mcp.server.fastmcp")
  types_mod = importlib.import_module("mcp.types")
  fastmcp_cls = getattr(fastmcp_mod, "FastMCP", None)
  if fastmcp_cls is None:
    raise ModuleNotFoundError(
        "mcp.server.fastmcp does not define FastMCP",
        name="mcp.server.fastmcp",
    )
  mcp_app = app or CstSimulationMcpApp()
  fast = fastmcp_cls(SERVER_NAME, instructions=SERVER_INSTRUCTIONS)

  def _register(
      fn: Callable[..., Any],
      name: str,
      ann: stdlib_mcp.ToolAnnotations,
  ) -> None:
    mcp_ann = types_mod.ToolAnnotations(**ann.to_dict())
    fast.add_tool(fn, name=name, annotations=mcp_ann)

  for method_name, annotations in _CORE_TOOL_SPECS:
    _register(getattr(mcp_app, method_name), method_name, annotations)

  typed_mod = _load_optional_typed_tools()
  if typed_mod is not None and hasattr(typed_mod, "register_typed_tools"):
    typed_mod.register_typed_tools(mcp_app, _register)

  return fast
