"""Core `ads-simulation` MCP server (16 core tools + 2 vendor proxy tools).

Exposes 18 guarded MCP tools covering Keysight ADS API search, detail hydration,
control-path routing, environment and FlexLM license checks, Start Menu &
companion solver
registry, async tokenized job management, Touchstone / Dataset / CITIfile /
Netlist parsing, Session 1 GUI window capture (`WM_CLOSE` modal dismissal), and
stdio JSON-RPC relays to Keysight's 3 bundled vendor MCP binaries (`ads-mcp`,
`keysight-xxpro-mcp`, `keysight-tcd-mcp`), plus an extension hook for typed
solver tools (`typed_tools.py` / `solvers.py`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import importlib
import os
import pathlib
import sys
import tempfile
from typing import Any

if __package__:
  from . import app_registry
  from . import hosts
  from . import jobs
  from . import knowledge
  from . import parsers
  from . import script_guard
  from . import stdlib_mcp
  from . import vendor_proxy
else:
  import app_registry  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import hosts  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import jobs  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import knowledge  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import script_guard  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import stdlib_mcp  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import vendor_proxy  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

SERVER_NAME = "ads-simulation"
SERVER_VERSION = "1.0.0"

SERVER_INSTRUCTIONS = (
    "Keysight ADS (`ads-simulation`) MCP server. Call `search_ads_api` and"
    " `recommend_control_path` before constructing scripts or netlists, verify"
    " seat availability with `check_license`, preview mutating executions with"
    " `dry_run=True`, and close or cancel only server-owned PIDs/jobs."
)

_AEL_RUNNER_BOOTSTRAP_PY = """
import os, pathlib, sys
ael_path = pathlib.Path(sys.argv[1]).resolve()
ael_text = ael_path.read_text(encoding="utf-8")
from keysight.ads import de
from keysight.ads import ael
ael.call.load(str(ael_path))
print("Executed AEL script:", ael_path.name, "bytes=", len(ael_text))
""".strip()


def log_stderr(message: str) -> None:
  """Writes diagnostic logs strictly to `stderr` so `stdout` stays pure RPC."""
  sys.stderr.write(f"[{SERVER_NAME}] {message}\n")
  sys.stderr.flush()


def ok_envelope(payload: Mapping[str, Any]) -> dict[str, Any]:
  """Wraps `payload` in a standard `ok: True` response envelope."""
  out = {"ok": True}
  out.update(payload)
  return out


def err_envelope(
    code: str,
    message: str,
    *,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds a structured `ok: False` error envelope."""
  out: dict[str, Any] = {
      "ok": False,
      "error": {"code": code, "message": message},
  }
  if extra:
    out.update(extra)
  return out


def _try_load_typed_extension_modules() -> list[Any]:
  """Loads optional sibling `typed_tools.py` / `solvers.py` modules if present."""
  loaded: list[Any] = []
  here = pathlib.Path(os.path.abspath(__file__)).parent
  for mod_stem in ("typed_tools", "solvers"):
    if not (here / f"{mod_stem}.py").is_file():
      continue
    try:
      if __package__:
        loaded.append(importlib.import_module(f"{__package__}.{mod_stem}"))
      else:
        loaded.append(importlib.import_module(mod_stem))
    except ImportError as exc:
      log_stderr(f"Optional module {mod_stem} could not be loaded: {exc}")
  return loaded


class AdsSimulationMcpApp:
  """Stateful container binding all 18 core + vendor-proxy ADS MCP tools."""

  def __init__(
      self,
      *,
      host: hosts.ExecutionHost | None = None,
      fake_mode: bool | None = None,
      store_dir: pathlib.Path | None = None,
      registry: app_registry.AppRegistry | None = None,
      knowledge_index: knowledge.AdsKnowledgeIndex | None = None,
  ) -> None:
    self.registry = registry or app_registry.AppRegistry()
    self.router = hosts.HostRouter(default_host=host, fake_mode=fake_mode)
    self.job_store = jobs.JobStore(self.router, store_dir=store_dir)
    self.knowledge = knowledge_index or knowledge.AdsKnowledgeIndex()
    self.vendor_proxy = vendor_proxy.VendorMcpProxy(self.router, self.job_store)
    self._extra_tools: list[stdlib_mcp.RegisteredTool] = []
    for ext_mod in _try_load_typed_extension_modules():
      for hook_name in (
          "build_registered_tools",
          "register_typed_tools",
          "get_typed_tools",
      ):
        hook = getattr(ext_mod, hook_name, None)
        if callable(hook):
          res = hook(self)
          if isinstance(res, Sequence):
            for item in res:
              if isinstance(item, stdlib_mcp.RegisteredTool):
                self._extra_tools.append(item)
          break

  @property
  def extra_tool_count(self) -> int:
    """Returns the number of sibling extension tools registered on this app."""
    return len(self._extra_tools)

  def register_extra_tool(
      self,
      name: str,
      fn: Callable[..., Any],
      *,
      description: str,
      read_only: bool,
      destructive: bool = False,
  ) -> None:
    """Allows sibling typed solver modules to register additional MCP tools."""
    in_schema, out_schema = stdlib_mcp.build_tool_schemas(name, fn)
    self._extra_tools.append(
        stdlib_mcp.RegisteredTool(
            name=name,
            description=description,
            fn=fn,
            annotations={
                "readOnlyHint": read_only,
                "destructiveHint": destructive,
                "idempotentHint": read_only,
                "openWorldHint": False,
            },
            input_schema=in_schema,
            output_schema=out_schema,
        )
    )

  # -------------------------------------------------------------------------
  # 1. Discovery, Environment & License Tools
  # -------------------------------------------------------------------------
  def search_ads_api(
      self,
      query: str = "",
      layer: str = "",
      solver: str = "",
      verified: str = "",
      module: str = "",
      limit: int = knowledge.DEFAULT_SEARCH_LIMIT,
      include_stats: bool = False,
  ) -> dict[str, Any]:
    """Searches Keysight ADS Python, AEL, netlist, CLI, and vendor MCP APIs.

    Empty `query` with any filter browses the filtered rows. Filters accept the
    `query_ads_api.py` values and aliases; `limit` is 1..50 (default 8);
    `include_stats` adds catalog-wide `counts_by_*`.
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
      return ok_envelope(res)
    except knowledge.KnowledgeError as exc:
      return err_envelope(exc.code, exc.message)

  def get_ads_api_detail(
      self,
      ids: list[str] | str,
      max_members: int = 200,
  ) -> dict[str, Any]:
    """Hydrates full untruncated ADS API details for 1..20 catalog IDs.

    Accepts a single ID string or a list of 1..20 `row_id`, `card_id`, or
    `family_id` values from `search_ads_api` (`max_members` in `1..500`,
    default `200`).
    """
    try:
      res = self.knowledge.get_api_detail(ids, max_members=max_members)
      return ok_envelope(res)
    except knowledge.KnowledgeError as exc:
      return err_envelope(exc.code, exc.message)

  def recommend_control_path(
      self,
      task: str,
      solver: str = "",
      app: str = "",
      os: str = "",
      limit: int = 3,
  ) -> dict[str, Any]:
    """Recommends ranked ADS MCP tools, CLI flags, and solver traps for `task`."""
    try:
      res = self.knowledge.recommend_control_path(
          task,
          solver=solver,
          app=app,
          os_name=os,
          limit=limit,
      )
      return ok_envelope(res)
    except knowledge.KnowledgeError as exc:
      return err_envelope(exc.code, exc.message)

  def describe_environment(
      self,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Discovers ADS install roots, bundled Python, lmutil, and vendor MCPs."""
    try:
      exec_host = self.router.select(target, host)
      info = exec_host.describe_environment(install_dir)
      return ok_envelope(info)
    except hosts.HostError as exc:
      return err_envelope(exc.code, exc.message)

  def check_license(
      self,
      feature: str = "",
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Queries FlexLM seat counts; reports numbers only when lmstat succeeded."""
    try:
      exec_host = self.router.select(target, host)
      lic = exec_host.check_license(feature=feature, install_dir=install_dir)
      if lic.get("error_code") == "license_unreachable":
        return err_envelope(
            "license_unreachable",
            str(lic.get("message") or "License server unreachable."),
            extra=lic,
        )
      return ok_envelope(lic)
    except hosts.HostError as exc:
      return err_envelope(exc.code, exc.message, extra=exc.details)

  # -------------------------------------------------------------------------
  # 2. Async Job Lifecycle & Output Parsing Tools
  # -------------------------------------------------------------------------
  def list_jobs(
      self,
      status: str = "",
      limit: int = 50,
  ) -> dict[str, Any]:
    """Lists server-owned ADS jobs filtered optionally by lifecycle `status`."""
    if int(limit) <= 0:
      return err_envelope("INVALID_LIMIT", "`limit` must be >= 1.")
    items = self.job_store.list_jobs(status_filter=status, limit=limit)
    return ok_envelope({"count": len(items), "jobs": items})

  def get_job_status(self, job_id: str) -> dict[str, Any]:
    """Refreshes and returns current status and PID metadata for `job_id`."""
    try:
      rec = self.job_store.refresh_job(job_id)
      return ok_envelope({"job": rec.to_dict(), "status": rec.status})
    except (jobs.JobStoreError, hosts.HostError) as exc:
      extra_details = exc.details if isinstance(exc, hosts.HostError) else None
      return err_envelope(exc.code, exc.message, extra=extra_details)

  def get_job_result(
      self,
      job_id: str,
      tail_lines: int = 80,
  ) -> dict[str, Any]:
    """Returns exit code, log tails, solver diagnosis, and artifacts for `job_id`."""
    try:
      payload = self.job_store.get_job_result_payload(
          job_id, tail_lines=tail_lines
      )
      return ok_envelope(payload)
    except (jobs.JobStoreError, hosts.HostError) as exc:
      extra_details = exc.details if isinstance(exc, hosts.HostError) else None
      return err_envelope(exc.code, exc.message, extra=extra_details)

  def cancel_job(self, job_id: str) -> dict[str, Any]:
    """Cancels a server-owned ADS job after verifying its `.ads_mcp_token`."""
    try:
      res = self.job_store.cancel_job(job_id)
      return ok_envelope(res)
    except (jobs.JobStoreError, hosts.HostError) as exc:
      extra_details = exc.details if isinstance(exc, hosts.HostError) else None
      return err_envelope(exc.code, exc.message, extra=extra_details)

  def fetch_job_files(
      self,
      job_id: str,
      output_dir: str = "",
      patterns: list[str] | None = None,
  ) -> dict[str, Any]:
    """Copies output artifacts from a job workdir to a local staging folder."""
    try:
      res = self.job_store.fetch_job_files(
          job_id,
          output_dir=output_dir,
          patterns=patterns or (),
      )
      return ok_envelope(res)
    except (jobs.JobStoreError, hosts.HostError) as exc:
      extra_details = exc.details if isinstance(exc, hosts.HostError) else None
      return err_envelope(exc.code, exc.message, extra=extra_details)

  def parse_result(
      self,
      path: str = "",
      kind: str = "auto",
      file_path: str = "",
      target: str = "auto",
      host: str = "",
  ) -> dict[str, Any]:
    """Parses Touchstone `.sNp`, ADS `.ds`, CITIfile `.afs`, `.ckt`, CSV, or XML."""
    resolved_path = (path or file_path).strip()
    if not resolved_path:
      return err_envelope(
          "MISSING_PATH", "Provide `path` (or `file_path`) to parse."
      )
    try:
      local_p = pathlib.Path(resolved_path)
      if local_p.is_file():
        raw_bytes = local_p.read_bytes()
      else:
        exec_host = self.router.select(target, host)
        raw_bytes = exec_host.read_bytes(resolved_path)
      parsed = parsers.parse_result_payload(
          raw_bytes, file_path=resolved_path, kind=kind
      )
      return ok_envelope(parsed)
    except hosts.HostError as exc:
      return err_envelope(exc.code, exc.message)
    except (ValueError, ET_ParseError) as exc:
      return err_envelope("PARSE_ERROR", str(exc))

  # -------------------------------------------------------------------------
  # 3. Generic Application Registry, Execution & GUI Window Tools
  # -------------------------------------------------------------------------
  def list_apps(
      self,
      category: str = "",
      batch_capable: bool = False,
      batch_only: bool = False,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Lists registered Keysight ADS Start Menu apps and companion solvers."""
    try:
      specs = self.registry.list_apps(
          category=category or None,
          batch_only=bool(batch_capable or batch_only),
      )
    except app_registry.AppRegistryError as exc:
      return err_envelope(exc.code, exc.message, extra=exc.to_dict())

    install_root: str | None = None
    installed_map: dict[str, bool] | None = None
    os_family = "windows"
    try:
      exec_host = self.router.select(target, host)
      os_family = exec_host.os_family
      install_root = exec_host.resolve_install_root(install_dir)
      installed_map = exec_host.check_apps_installed(install_root, specs)
    except hosts.HostError:
      pass

    items = [
        s.to_summary_dict(install_root, installed_map, os_family=os_family)
        for s in specs
    ]
    return ok_envelope({
        "count": len(items),
        "install_root": install_root,
        "categories": list(app_registry.ALL_CATEGORIES),
        "apps": items,
    })

  def launch_app(
      self,
      app: str,
      mode: str = "headless",
      args: list[str] | None = None,
      dry_run: bool = False,
      dismiss_license_warning: bool = True,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Launches a registered ADS app or solver in batch/headless or GUI mode."""
    try:
      spec = self.registry.resolve(app)
    except app_registry.AppRegistryError as exc:
      return err_envelope(exc.code, exc.message, extra=exc.to_dict())

    extra_args = list(args or ())
    guard_res = script_guard.inspect_cli_args(extra_args)
    if not guard_res.ok:
      first = guard_res.violations[0]
      return err_envelope(
          "SCRIPT_GUARD_BLOCKED",
          first.message,
          extra={"guard": guard_res.to_dict()},
      )

    try:
      ctx, _ = hosts.resolve_execution_context(
          self.router,
          target=target,
          host=host,
          install_dir=install_dir,
          dry_run=dry_run,
      )
      argv = self.registry.build_launch_command(
          spec,
          ctx.install_root,
          mode=mode,
          extra_args=extra_args,
          os_family=ctx.os_family,
      )
    except (app_registry.AppRegistryError, hosts.HostError) as exc:
      return err_envelope(exc.code, exc.message)

    norm_mode = (
        "gui" if mode.strip().lower() in ("gui", "gui_session1") else "headless"
    )

    if dry_run:
      return ok_envelope({
          "dry_run": True,
          "app": spec.to_summary_dict(
              ctx.install_root, os_family=ctx.os_family
          ),
          "mode": mode,
          "normalized_mode": norm_mode,
          "command": argv,
          "host_resolved": ctx.host_resolved,
          "guard": guard_res.to_dict(),
          "warnings": [ctx.warning] if ctx.warning else [],
      })

    exec_host = ctx.exec_host
    install_root = ctx.install_root
    assert exec_host is not None

    try:
      queued_pids = self.job_store.wait_for_solver_slot(
          exec_host,
          allow_concurrent=allow_concurrent,
          queue_timeout=queue_timeout,
      )
      rec = self.job_store.create_and_spawn_job(
          exec_host=exec_host,
          spec=spec,
          argv=argv,
          install_root=install_root,
          mode=norm_mode,
          language="cli",
          target=target,
          host_alias=host,
          queued_behind_pids=queued_pids,
      )
      dismissed_modals: list[dict[str, Any]] = []
      if norm_mode == "gui" and dismiss_license_warning and rec.pid:
        dismissed_modals = exec_host.dismiss_license_warning_modal(
            rec.pid, child_pid=rec.child_pid
        )
      if norm_mode == "headless":
        rec = self.job_store.wait_for_job(rec.job_id, timeout_sec=30.0)
    except (jobs.JobStoreError, hosts.HostError) as exc:
      extra_details = exc.details if isinstance(exc, hosts.HostError) else None
      return err_envelope(exc.code, exc.message, extra=extra_details)

    return ok_envelope({
        "dry_run": False,
        "job": rec.to_dict(),
        "pid": rec.pid,
        "status": rec.status,
        "command": list(rec.command),
        "dismissed_modals": dismissed_modals,
    })

  def run_app_script(
      self,
      app: str,
      script: str = "",
      language: str = "python",
      args: list[str] | None = None,
      dry_run: bool = False,
      wait: bool = True,
      timeout: float = 120.0,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Stages and executes a guarded Python, AEL, netlist, or CLI script."""
    try:
      spec = self.registry.resolve(app)
    except app_registry.AppRegistryError as exc:
      return err_envelope(exc.code, exc.message, extra=exc.to_dict())

    lang_norm = language.strip().lower()
    if lang_norm == "py":
      lang_norm = "python"
    elif lang_norm in ("ckt", "spice"):
      lang_norm = "netlist"

    extra_args = list(args or ())
    cli_guard = script_guard.inspect_cli_args(extra_args)
    if not cli_guard.ok:
      first = cli_guard.violations[0]
      return err_envelope(
          "SCRIPT_GUARD_BLOCKED",
          first.message,
          extra={"guard": cli_guard.to_dict()},
      )

    if lang_norm != "cli":
      guard_res = script_guard.inspect_script(script, language=lang_norm)
      if not guard_res.ok:
        first = guard_res.violations[0]
        return err_envelope(
            "SCRIPT_GUARD_BLOCKED",
            first.message,
            extra={"guard": guard_res.to_dict()},
        )
    else:
      guard_res = cli_guard

    ext_map = {
        "python": "run_script.py",
        "ael": "run_script.ael",
        "netlist": "run_netlist.ckt",
        "cli": "",
    }
    script_filename = ext_map.get(lang_norm, "run_script.txt")

    try:
      ctx, _ = hosts.resolve_execution_context(
          self.router,
          target=target,
          host=host,
          install_dir=install_dir,
          dry_run=dry_run,
      )
      preview_script_path = (
          hosts.join_os_path(ctx.os_family, "<job_workdir>", script_filename)
          if script_filename
          else ""
      )
      preview_ael_runner = (
          hosts.join_os_path(
              ctx.os_family, "<job_workdir>", "_ads_ael_runner.py"
          )
          if lang_norm == "ael"
          else None
      )
      preview_argv = self.registry.build_script_command(
          spec,
          ctx.install_root,
          preview_script_path,
          language=lang_norm,
          ael_runner_path=preview_ael_runner,
          extra_args=extra_args,
          os_family=ctx.os_family,
      )
    except (app_registry.AppRegistryError, hosts.HostError) as exc:
      return err_envelope(exc.code, exc.message)

    if dry_run:
      return ok_envelope({
          "dry_run": True,
          "app": spec.key,
          "app_name": spec.name,
          "language": lang_norm,
          "command": preview_argv,
          "host_resolved": ctx.host_resolved,
          "guard": guard_res.to_dict(),
          "warnings": [ctx.warning] if ctx.warning else [],
      })

    exec_host = ctx.exec_host
    install_root = ctx.install_root
    assert exec_host is not None

    try:
      queued_pids = self.job_store.wait_for_solver_slot(
          exec_host,
          allow_concurrent=allow_concurrent,
          queue_timeout=queue_timeout,
      )
      # Build real workdir paths via temporary job staging
      staged: dict[str, bytes] = {}
      if script_filename:
        staged[script_filename] = script.encode("utf-8")
      if lang_norm == "ael":
        staged["_ads_ael_runner.py"] = _AEL_RUNNER_BOOTSTRAP_PY.encode("utf-8")

      # Spawn with placeholder-resolved paths inside create_and_spawn_job:
      rec = self._spawn_staged_script_job(
          exec_host=exec_host,
          spec=spec,
          install_root=install_root,
          lang_norm=lang_norm,
          script_filename=script_filename,
          staged=staged,
          extra_args=extra_args,
          target=target,
          host_alias=host,
          queued_pids=queued_pids,
      )
      if wait:
        rec = self.job_store.wait_for_job(rec.job_id, timeout_sec=timeout)
        result_payload = self.job_store.get_job_result_payload(rec.job_id)
        return ok_envelope({"dry_run": False, **result_payload})
      return ok_envelope({
          "dry_run": False,
          "job": rec.to_dict(),
          "status": rec.status,
      })
    except (jobs.JobStoreError, hosts.HostError) as exc:
      extra_details = exc.details if isinstance(exc, hosts.HostError) else None
      return err_envelope(exc.code, exc.message, extra=extra_details)

  def _spawn_staged_script_job(
      self,
      *,
      exec_host: hosts.ExecutionHost,
      spec: app_registry.AppSpec,
      install_root: str,
      lang_norm: str,
      script_filename: str,
      staged: dict[str, bytes],
      extra_args: Sequence[str],
      target: str,
      host_alias: str,
      queued_pids: Sequence[int],
  ) -> jobs.JobRecord:
    """Creates a tokenized workdir, resolves script paths, and spawns the job."""
    # Pre-create workdir via a deterministic job ID inside create_and_spawn_job:
    # We pass relative filenames since `cwd` of `spawn_process` IS `work_dir`!
    ael_runner = "_ads_ael_runner.py" if lang_norm == "ael" else None
    argv = self.registry.build_script_command(
        spec,
        install_root,
        script_filename,
        language=lang_norm,
        ael_runner_path=ael_runner,
        extra_args=extra_args,
        os_family=exec_host.os_family,
    )
    return self.job_store.create_and_spawn_job(
        exec_host=exec_host,
        spec=spec,
        argv=argv,
        install_root=install_root,
        mode="headless",
        language=lang_norm,
        target=target,
        host_alias=host_alias,
        staged_files=staged,
        queued_behind_pids=queued_pids,
    )

  def capture_app_window(
      self,
      app: str = "",
      pid: int | None = None,
      window_title: str = "",
      output_path: str = "",
      dismiss_license_warning: bool = True,
      target: str = "auto",
      host: str = "",
  ) -> dict[str, Any]:
    """Captures an owned ADS GUI window, dismissing License Warning via WM_CLOSE."""
    spec: app_registry.AppSpec | None = None
    if app and app.strip():
      try:
        spec = self.registry.resolve(app)
      except app_registry.AppRegistryError as exc:
        return err_envelope(exc.code, exc.message, extra=exc.to_dict())

    resolved_pid: int = 0
    child_pid: int | None = None
    try:
      exec_host = self.router.select(target, host)
      if pid is not None:
        rec = self.job_store.get_owned_record_for_pid(int(pid))
        resolved_pid = rec.pid or int(pid)
        child_pid = rec.child_pid
      elif spec is not None:
        # Locate newest server-owned GUI job for `spec` if running.
        active = [
            j
            for j in self.job_store.list_jobs(limit=50)
            if j.get("app_key") == spec.key
            and j.get("mode") == "gui"
            and j.get("status") == "RUNNING"
            and j.get("pid")
        ]
        if active:
          resolved_pid = int(active[0]["pid"])
          child_pid = (
              int(active[0]["child_pid"])
              if active[0].get("child_pid")
              else None
          )
        elif not exec_host.is_fake:
          return err_envelope(
              "NO_OWNED_GUI_SESSION",
              f"No active server-owned GUI process found for {spec.name!r}."
              " Launch it with `launch_app(..., mode='gui')` first.",
          )
      else:
        return err_envelope(
            "MISSING_TARGET_WINDOW",
            "Provide either `pid` (server-owned) or `app`.",
        )

      expected_t = (
          window_title
          or (spec.gui_window_title if spec and spec.gui_window_title else "")
          or (spec.name if spec else "")
      )
      cap = exec_host.capture_window(
          resolved_pid,
          child_pid=child_pid,
          expected_title=expected_t,
          dismiss_license_warning=dismiss_license_warning,
      )
      discovered_child = cap.get("child_pid")
      if (
          resolved_pid > 0
          and isinstance(discovered_child, int)
          and discovered_child > 0
      ):
        self.job_store.register_child_pid(resolved_pid, discovered_child)
      if output_path and output_path.strip() and cap.get("screenshot_path"):
        raw_out = output_path.strip()
        out_p = pathlib.Path(raw_out).expanduser().resolve()
        allowed_roots = (
            self.job_store.store_dir.resolve(),
            pathlib.Path(tempfile.gettempdir()).resolve(),
        )
        within_allowed = any(
            out_p != root
            and out_p.is_relative_to(root)
            and script_guard.is_strictly_within_workdir(str(out_p), str(root))
            for root in allowed_roots
        )
        if not within_allowed:
          return err_envelope(
              "INVALID_OUTPUT_PATH",
              f"output_path {raw_out!r} must resolve inside the MCP job store"
              " or system temp directory.",
          )
        raw = exec_host.read_bytes(str(cap["screenshot_path"]))
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(raw)
        cap["local_output_path"] = str(out_p)
      return ok_envelope(cap)
    except (jobs.JobStoreError, hosts.HostError) as exc:
      extra_details = exc.details if isinstance(exc, hosts.HostError) else None
      return err_envelope(exc.code, exc.message, extra=extra_details)

  def close_app(
      self,
      pid: int,
      app: str = "",
  ) -> dict[str, Any]:
    """Closes a server-owned ADS PID after verifying `.ads_mcp_token`."""
    expected_spec: app_registry.AppSpec | None = None
    if app and app.strip():
      try:
        expected_spec = self.registry.resolve(app)
      except app_registry.AppRegistryError as exc:
        return err_envelope(exc.code, exc.message, extra=exc.to_dict())

    try:
      res = self.job_store.close_owned_app(
          int(pid), expected_spec=expected_spec
      )
      return ok_envelope(res)
    except (jobs.JobStoreError, hosts.HostError) as exc:
      extra_details = exc.details if isinstance(exc, hosts.HostError) else None
      return err_envelope(exc.code, exc.message, extra=extra_details)

  # -------------------------------------------------------------------------
  # 4. Bundled Keysight Vendor MCP Stdio Relay Tools
  # -------------------------------------------------------------------------
  def vendor_mcp_list_tools(
      self,
      server: str,
      include_session_tools: bool = True,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 30.0,
  ) -> dict[str, Any]:
    """Lists tools on `ads-mcp`, `keysight-xxpro-mcp`, or `keysight-tcd-mcp`."""
    return self.vendor_proxy.list_tools(
        server,
        include_session_tools=include_session_tools,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  def vendor_mcp_call(
      self,
      server: str,
      tool: str,
      arguments: dict[str, Any] | None = None,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 60.0,
  ) -> dict[str, Any]:
    """Calls a guarded tool on a bundled Keysight vendor MCP server."""
    return self.vendor_proxy.call_tool(
        server,
        tool,
        arguments=arguments,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  # -------------------------------------------------------------------------
  # Tool Registration Table
  # -------------------------------------------------------------------------
  def registered_tools(self) -> list[stdlib_mcp.RegisteredTool]:
    """Returns all 18 core + vendor-proxy tools (plus any typed solver tools)."""
    specs: list[tuple[str, Callable[..., Any], bool, bool]] = [
        ("search_ads_api", self.search_ads_api, True, False),
        ("get_ads_api_detail", self.get_ads_api_detail, True, False),
        ("recommend_control_path", self.recommend_control_path, True, False),
        ("describe_environment", self.describe_environment, True, False),
        ("check_license", self.check_license, True, False),
        ("list_jobs", self.list_jobs, True, False),
        ("get_job_status", self.get_job_status, True, False),
        ("get_job_result", self.get_job_result, True, False),
        ("cancel_job", self.cancel_job, False, True),
        ("fetch_job_files", self.fetch_job_files, False, False),
        ("parse_result", self.parse_result, True, False),
        ("list_apps", self.list_apps, True, False),
        ("launch_app", self.launch_app, False, False),
        ("run_app_script", self.run_app_script, False, False),
        ("capture_app_window", self.capture_app_window, True, False),
        ("close_app", self.close_app, False, True),
        ("vendor_mcp_list_tools", self.vendor_mcp_list_tools, True, False),
        ("vendor_mcp_call", self.vendor_mcp_call, False, False),
    ]
    tools: list[stdlib_mcp.RegisteredTool] = []
    for name, fn, ro, destr in specs:
      in_schema, out_schema = stdlib_mcp.build_tool_schemas(name, fn)
      tools.append(
          stdlib_mcp.RegisteredTool(
              name=name,
              description=(fn.__doc__ or name).strip(),
              fn=fn,
              annotations={
                  "readOnlyHint": ro,
                  "destructiveHint": destr,
                  "idempotentHint": ro,
                  "openWorldHint": False,
              },
              input_schema=in_schema,
              output_schema=out_schema,
          )
      )
    tools.extend(self._extra_tools)
    return tools


ET_ParseError = parsers.ET.ParseError


def create_stdlib_server(
    app: AdsSimulationMcpApp | None = None,
) -> stdlib_mcp.StdlibMcpServer:
  """Constructs a zero-dependency `StdlibMcpServer` bound to `app`."""
  mcp_app = app or AdsSimulationMcpApp()
  return stdlib_mcp.StdlibMcpServer(
      SERVER_NAME,
      version=SERVER_VERSION,
      instructions=SERVER_INSTRUCTIONS,
      tools=mcp_app.registered_tools(),
  )


def create_fastmcp_server(app: AdsSimulationMcpApp | None = None) -> Any:
  """Constructs a `FastMCP` server with identical tool schemas & annotations."""
  import mcp.server.fastmcp as fastmcp_mod  # pylint: disable=g-import-not-at-top
  from mcp import types as mcp_types  # pylint: disable=g-import-not-at-top

  fastmcp_cls = getattr(fastmcp_mod, "FastMCP", None)
  if fastmcp_cls is None:
    raise ModuleNotFoundError(
        "mcp.server.fastmcp does not define FastMCP",
        name="mcp.server.fastmcp",
    )

  mcp_app = app or AdsSimulationMcpApp()
  srv = fastmcp_cls(
      SERVER_NAME,
      instructions=SERVER_INSTRUCTIONS,
  )
  for t in mcp_app.registered_tools():
    ann = mcp_types.ToolAnnotations(
        readOnlyHint=bool(t.annotations.get("readOnlyHint", False)),
        destructiveHint=bool(t.annotations.get("destructiveHint", False)),
        idempotentHint=bool(t.annotations.get("idempotentHint", False)),
        openWorldHint=bool(t.annotations.get("openWorldHint", False)),
    )
    srv.add_tool(
        t.fn,
        name=t.name,
        description=t.description,
        annotations=ann,
    )
  return srv
