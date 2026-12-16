"""Canonical 26-tool `ansys-simulation` MCP server shared across transports.

Defines a single tool registry consumed by both `FastMCP` (when `mcp` is
installed) and `StdlibMcpServer` (zero-dependency Day-0 fallback). Never imports
`ansys.aedt.core` or `pyedb` in the server process, logs strictly to `stderr`,
and returns structured `{ok, ..., error: {code, message}}` dictionaries.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import importlib
import inspect
import sys
from typing import Any, TYPE_CHECKING

if not TYPE_CHECKING and "execute_guard" not in globals():
  import execute_guard  # pylint: disable=g-import-not-at-top
  import install_detect  # pylint: disable=g-import-not-at-top
  import knowledge  # pylint: disable=g-import-not-at-top
  import launcher  # pylint: disable=g-import-not-at-top
  import session_discovery  # pylint: disable=g-import-not-at-top
  import stdlib_mcp  # pylint: disable=g-import-not-at-top
  import target as target_mod  # pylint: disable=g-import-not-at-top
  import worker_client as worker_client_mod  # pylint: disable=g-import-not-at-top

SERVER_NAME = "ansys-simulation"
SERVER_VERSION = "1.0.0"

INSTRUCTIONS = (
    "Generalized Ansys Electronics Desktop (AEDT) and PyEDB MCP server. "
    "Use recommend_control_path and search_ansys_api first to select the right "
    "API or automation layer. Use describe_environment and inspect_edb without "
    "launching AEDT. Every live AEDT tool requires an explicit pid, port, or "
    "host + port target (call list_aedt_sessions or launch_aedt first). Call "
    "release_connection when finished so AEDT and open projects stay running."
)

_ANN_READONLY: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_ANN_LAUNCH: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}
_ANN_SAFE_IDEMPOTENT: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_ANN_SAFE_MUTATE: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}
_ANN_GUARDED_EXEC: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": True,
}


def _ok_envelope(payload: dict[str, Any]) -> dict[str, Any]:
  if "ok" in payload:
    return dict(payload)
  return {"ok": True, **payload}


def _err_envelope(
    code: str,
    message: str,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
  out: dict[str, Any] = {
      "ok": False,
      "error": {"code": code, "message": message},
  }
  if extra:
    out.update(extra)
  return out


def _log_stderr(message: str) -> None:
  sys.stderr.write(f"[ansys-simulation-mcp] {message}\n")
  sys.stderr.flush()


class AnsysSimulationMcpApp:
  """Holds injectable dependencies and builds the 26-tool registry."""

  def __init__(
      self,
      *,
      worker_client: Any | None = None,
      discovery: Any | None = None,
      aedt_launcher: Any | None = None,
      env_reporter: Callable[[], dict[str, Any]] | None = None,
      knowledge_module: Any | None = None,
  ) -> None:
    self.worker_client = worker_client or worker_client_mod.WorkerClient()
    self.discovery = discovery or session_discovery.SessionDiscovery(
        worker_client=self.worker_client
    )
    self.aedt_launcher = aedt_launcher or launcher.AedtLauncher(
        worker_client=self.worker_client
    )
    self.env_reporter = (
        env_reporter or install_detect.collect_environment_report
    )
    self.knowledge_module = knowledge_module or knowledge

  async def _session_call(
      self,
      command: str,
      *,
      pid: int | None,
      port: int | None,
      host: str = "",
      arguments: dict[str, Any] | None = None,
      timeout: float | None = None,
  ) -> dict[str, Any]:
    try:
      session_target = target_mod.SessionTarget.from_values(
          pid=pid, port=port, host=host
      )
    except target_mod.TargetValidationError as exc:
      return _err_envelope("INVALID_TARGET", str(exc))

    try:
      result = await self.worker_client.execute_async(
          session_target,
          command,
          arguments or {},
          timeout=timeout,
      )
    except worker_client_mod.WorkerTimeoutError as exc:
      return _err_envelope("TIMEOUT", str(exc))
    except worker_client_mod.WorkerRemoteError as exc:
      code = exc.code.upper()
      return _err_envelope(code, exc.message)
    except worker_client_mod.WorkerClientError as exc:
      return _err_envelope("WORKER_ERROR", str(exc))
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _log_stderr(f"Unexpected error in {command}: {exc}")
      return _err_envelope("INTERNAL_ERROR", str(exc))

    if not isinstance(result, dict):
      return _err_envelope(
          "PROTOCOL_ERROR",
          f"AEDT worker command '{command}' returned a non-object result.",
      )
    return _ok_envelope(result)

  def build_tools(self) -> list[stdlib_mcp.RegisteredTool]:
    """Builds the ordered 26-tool registry (25 standard + 1 legacy alias)."""
    app_self = self

    async def search_ansys_api(
        query: str = "",
        layer: str = "",
        solver: str = "",
        module: str = "",
        verified: str = "",
        limit: int = 8,
        include_stats: bool = False,
    ) -> dict[str, Any]:
      """Search Ansys API signatures across all layers and solvers."""
      try:
        fn = getattr(
            app_self.knowledge_module,
            "search",
            getattr(app_self.knowledge_module, "search_ansys_api", None),
        )
        if not callable(fn):
          return _err_envelope(
              "UNAVAILABLE", "knowledge.search is not available."
          )
        res = await asyncio.to_thread(
            fn,
            query=query,
            layer=layer,
            solver=solver,
            module=module,
            verified=verified,
            limit=limit,
            include_stats=include_stats,
        )
        return (
            _ok_envelope(res)
            if isinstance(res, dict)
            else {"ok": True, "result": res}
        )
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return _err_envelope("SEARCH_ERROR", str(exc))

    scope_fn = getattr(app_self.knowledge_module, "search_scope_summary", None)
    try:
      scope = scope_fn() if callable(scope_fn) else ""
    except Exception:  # pylint: disable=broad-exception-caught
      scope = ""
    search_ansys_api.__doc__ = (
        "Search Ansys API signatures"
        + (f" across {scope}" if scope else " across all layers and solvers")
        + ". Empty query browses by layer/solver/module filters; layer='python'"
        " spans pyaedt and pyedb. verified is accepted but ignored with a"
        " warning (Ansys rows carry no verification status). limit is 1..50"
        " (default 8); include_stats adds counts_by_* dicts."
    )

    async def get_ansys_api_detail(
        ids: list[str] | str,
        max_members: int = 200,
    ) -> dict[str, Any]:
      """Hydrate full untruncated Ansys API records for 1..20 catalog IDs.

      Accepts a single ID or list of 1..20 row_id, card_id, or family_id values
      from search_ansys_api (max_members 1..500, default 200). Returns full
      fields, card_members, family_members, family_total_count, reference_files,
      and not_found_ids.
      """
      try:
        fn = getattr(
            app_self.knowledge_module,
            "get_detail",
            getattr(app_self.knowledge_module, "get_ansys_api_detail", None),
        )
        if not callable(fn):
          return _err_envelope(
              "UNAVAILABLE", "knowledge.get_detail is not available."
          )
        res = await asyncio.to_thread(fn, ids=ids, max_members=max_members)
        return (
            _ok_envelope(res)
            if isinstance(res, dict)
            else {"ok": True, "result": res}
        )
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return _err_envelope("DETAIL_ERROR", str(exc))

    async def recommend_control_path(
        task: str,
        os: str = "",  # pylint: disable=redefined-builtin
        has_live_session: bool = False,
        board_objects: int = 0,
        solver: str = "",
    ) -> dict[str, Any]:
      """Recommend ranked Ansys automation paths, preconditions, and platform traps."""
      try:
        fn = getattr(
            app_self.knowledge_module,
            "recommend",
            getattr(app_self.knowledge_module, "recommend_control_path", None),
        )
        if not callable(fn):
          return _err_envelope(
              "UNAVAILABLE", "knowledge.recommend is not available."
          )
        res = await asyncio.to_thread(
            fn,
            task=task,
            os=os,
            has_live_session=has_live_session,
            board_objects=board_objects,
            solver=solver,
        )
        return (
            _ok_envelope(res)
            if isinstance(res, dict)
            else {"ok": True, "result": res}
        )
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return _err_envelope("RECOMMEND_ERROR", str(exc))

    async def describe_environment() -> dict[str, Any]:
      """Report OS, detected AEDT installs, Python/package availability, and setup command."""
      try:
        report = await asyncio.to_thread(app_self.env_reporter)
        return _ok_envelope(report)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return _err_envelope("ENVIRONMENT_ERROR", str(exc))

    async def inspect_edb(
        aedb_path: str,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Inspect an .aedb database headlessly without launching AEDT GUI."""
      if not isinstance(aedb_path, str) or not aedb_path.strip():
        return _err_envelope(
            "INVALID_ARGUMENT", "aedb_path must be a non-empty string."
        )
      if timeout <= 0:
        return _err_envelope("INVALID_ARGUMENT", "timeout must be positive.")
      try:
        res = await app_self.worker_client.execute_headless_async(
            "inspect_edb",
            {"aedb_path": aedb_path.strip()},
            timeout=timeout,
            required_module="pyedb",
        )
        if not isinstance(res, dict):
          return _err_envelope(
              "PROTOCOL_ERROR", "inspect_edb worker returned a non-object."
          )
        return _ok_envelope(res)
      except worker_client_mod.WorkerTimeoutError as exc:
        return _err_envelope("TIMEOUT", str(exc))
      except worker_client_mod.WorkerRemoteError as exc:
        return _err_envelope(exc.code.upper(), exc.message)
      except worker_client_mod.WorkerClientError as exc:
        return _err_envelope("WORKER_ERROR", str(exc))
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return _err_envelope("EDB_INSPECT_ERROR", str(exc))

    async def list_aedt_sessions() -> dict[str, Any]:
      """List running local AEDT processes and listening gRPC ports without attaching."""
      try:
        sessions = await asyncio.to_thread(app_self.discovery.list_sessions)
        return {
            "ok": True,
            "sessions": sessions,
            "selection_required": True,
        }
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return _err_envelope("DISCOVERY_ERROR", str(exc))

    async def launch_aedt(
        version: str = "",
        install_dir: str = "",
        non_graphical: bool = False,
        linux_compat: bool = False,
        port: int = 0,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
      """Launch an AEDT gRPC session (auto-detecting newest version when omitted)."""
      try:
        launched = await asyncio.to_thread(
            app_self.aedt_launcher.launch,
            version=version,
            install_dir=install_dir or None,
            non_graphical=non_graphical,
            linux_compat=linux_compat,
            port=port,
            timeout=timeout,
        )
        return _ok_envelope(launched)
      except launcher.AedtLicenseUnreachableError as exc:
        return _err_envelope(exc.code, str(exc), extra=exc.details)
      except launcher.AedtLaunchError as exc:
        return _err_envelope("LAUNCH_ERROR", str(exc))
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return _err_envelope("LAUNCH_ERROR", str(exc))

    async def check_aedt_connection(
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Probe PyAEDT gRPC connectivity against one explicit PID or host/port."""
      return await app_self._session_call(
          "ping", pid=pid, port=port, host=host, timeout=timeout
      )

    async def release_connection(
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Disconnect the PyAEDT broker without closing AEDT or open projects."""
      try:
        session_target = target_mod.SessionTarget.from_values(
            pid=pid, port=port, host=host
        )
      except target_mod.TargetValidationError as exc:
        return _err_envelope("INVALID_TARGET", str(exc))
      try:
        released = await app_self.worker_client.release_async(
            session_target, timeout=timeout
        )
        return _ok_envelope(released)
      except worker_client_mod.WorkerClientError as exc:
        return _err_envelope("WORKER_ERROR", str(exc))
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return _err_envelope("RELEASE_ERROR", str(exc))

    async def get_project_info(
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Return open projects, designs, active design, and solver type."""
      return await app_self._session_call(
          "project_info", pid=pid, port=port, host=host, timeout=timeout
      )

    async def open_project(
        project_path: str,
        design_name: str = "",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Open an .aedt or .aedtz project in the targeted AEDT session."""
      return await app_self._session_call(
          "open_project",
          pid=pid,
          port=port,
          host=host,
          arguments={"project_path": project_path, "design_name": design_name},
          timeout=timeout,
      )

    async def create_design(
        project_name: str,
        design_name: str,
        app_type: str = "Hfss",
        solution_type: str = "",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Create or activate a design for any supported AEDT solver class."""
      return await app_self._session_call(
          "create_design",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "project_name": project_name,
              "design_name": design_name,
              "app_type": app_type,
              "solution_type": solution_type,
          },
          timeout=timeout,
      )

    async def create_hfss_design(
        project_name: str,
        design_name: str,
        solution_type: str = "DrivenModal",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Legacy-compatible alias creating or activating a 3D HFSS design."""
      return await app_self._session_call(
          "create_hfss_design",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "project_name": project_name,
              "design_name": design_name,
              "solution_type": solution_type,
          },
          timeout=timeout,
      )

    async def import_edb(
        aedb_path: str,
        project_name: str = "",
        design_name: str = "",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 120.0,
    ) -> dict[str, Any]:
      """Import an .aedb database into HFSS 3D Layout in the targeted session."""
      return await app_self._session_call(
          "import_edb",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "aedb_path": aedb_path,
              "project_name": project_name,
              "design_name": design_name,
          },
          timeout=timeout,
      )

    async def save_project(
        path: str = "",
        project_name: str = "",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Save the active or named project in the targeted AEDT session."""
      return await app_self._session_call(
          "save_project",
          pid=pid,
          port=port,
          host=host,
          arguments={"path": path, "project_name": project_name},
          timeout=timeout,
      )

    async def close_projects(
        project_names: list[str],
        save: bool = False,
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Close only the named projects without quitting the AEDT session."""
      return await app_self._session_call(
          "close_projects",
          pid=pid,
          port=port,
          host=host,
          arguments={"project_names": project_names, "save": save},
          timeout=timeout,
      )

    async def archive_project(
        archive_path: str,
        project_name: str = "",
        include_external_files: bool = True,
        include_results_file: bool = True,
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 120.0,
    ) -> dict[str, Any]:
      """Archive a project to an .aedtz bundle in the targeted AEDT session."""
      return await app_self._session_call(
          "archive_project",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "archive_path": archive_path,
              "project_name": project_name,
              "include_external_files": include_external_files,
              "include_results_file": include_results_file,
          },
          timeout=timeout,
      )

    async def list_setups(
        project_name: str,
        design_name: str,
        app_type: str = "",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """List analysis setups, sweeps, ports, and boundaries for a design."""
      return await app_self._session_call(
          "list_setups",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "project_name": project_name,
              "design_name": design_name,
              "app_type": app_type,
          },
          timeout=timeout,
      )

    async def create_setup(
        project_name: str,
        design_name: str,
        setup_name: str,
        setup_type: str = "",
        props: dict[str, Any] | None = None,
        app_type: str = "",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Create a solver setup on a design with optional setup properties."""
      return await app_self._session_call(
          "create_setup",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "project_name": project_name,
              "design_name": design_name,
              "setup_name": setup_name,
              "setup_type": setup_type,
              "props": props or {},
              "app_type": app_type,
          },
          timeout=timeout,
      )

    async def add_sweep(
        project_name: str,
        design_name: str,
        setup_name: str,
        sweep_name: str = "",
        start_frequency: float = 1.0,
        stop_frequency: float = 10.0,
        count: int | None = 101,
        step_size: float | None = None,
        unit: str = "GHz",
        sweep_type: str = "Interpolating",
        app_type: str = "",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Add a frequency sweep to an existing solver setup."""
      return await app_self._session_call(
          "add_sweep",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "project_name": project_name,
              "design_name": design_name,
              "setup_name": setup_name,
              "sweep_name": sweep_name,
              "start_frequency": start_frequency,
              "stop_frequency": stop_frequency,
              "count": count,
              "step_size": step_size,
              "unit": unit,
              "sweep_type": sweep_type,
              "app_type": app_type,
          },
          timeout=timeout,
      )

    async def start_analysis(
        project_name: str,
        design_name: str,
        setup_name: str = "",
        blocking: bool = False,
        app_type: str = "",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Start a solver analysis across any supported AEDT product line."""
      return await app_self._session_call(
          "start_analysis",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "project_name": project_name,
              "design_name": design_name,
              "setup_name": setup_name,
              "blocking": blocking,
              "app_type": app_type,
          },
          timeout=timeout,
      )

    async def get_analysis_status(
        project_name: str,
        design_name: str,
        setup_name: str = "",
        app_type: str = "",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Return running state, setup names, and platform MainWin warnings."""
      return await app_self._session_call(
          "analysis_status",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "project_name": project_name,
              "design_name": design_name,
              "setup_name": setup_name,
              "app_type": app_type,
          },
          timeout=timeout,
      )

    async def export_touchstone(
        project_name: str,
        design_name: str,
        output_file: str,
        setup_name: str = "",
        sweep_name: str = "",
        app_type: str = "",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Export S-parameters to a Touchstone (.sNp) file."""
      return await app_self._session_call(
          "export_touchstone",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "project_name": project_name,
              "design_name": design_name,
              "output_file": output_file,
              "setup_name": setup_name,
              "sweep_name": sweep_name,
              "app_type": app_type,
          },
          timeout=timeout,
      )

    async def export_report_data(
        project_name: str,
        design_name: str,
        output_file: str = "",
        plot_name: str = "",
        expressions: list[str] | None = None,
        setup_sweep_name: str = "",
        app_type: str = "",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Export solution or report data to CSV or structured summary."""
      return await app_self._session_call(
          "export_report_data",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "project_name": project_name,
              "design_name": design_name,
              "output_file": output_file,
              "plot_name": plot_name,
              "expressions": expressions,
              "setup_sweep_name": setup_sweep_name,
              "app_type": app_type,
          },
          timeout=timeout,
      )

    async def export_image(
        project_name: str,
        design_name: str,
        output_file: str,
        orientation: str = "isometric",
        show_axis: bool = True,
        show_grid: bool = True,
        width: int = 1920,
        height: int = 1080,
        app_type: str = "",
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Export a 3D model, 3D Layout, or schematic image to disk."""
      return await app_self._session_call(
          "export_image",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "project_name": project_name,
              "design_name": design_name,
              "output_file": output_file,
              "orientation": orientation,
              "show_axis": show_axis,
              "show_grid": show_grid,
              "width": width,
              "height": height,
              "app_type": app_type,
          },
          timeout=timeout,
      )

    async def execute_pyaedt(
        code: str,
        project_name: str = "",
        design_name: str = "",
        app_type: str = "",
        dry_run: bool = True,
        pid: int | None = None,
        port: int | None = None,
        host: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Validate (dry_run=True) or execute AST-guarded PyAEDT code (32 KB cap)."""
      if timeout <= 0:
        return _err_envelope("INVALID_ARGUMENT", "timeout must be positive.")

      guard = await asyncio.to_thread(
          execute_guard.inspect_code, code, app_type=app_type, dry_run=dry_run
      )
      if not guard.ok:
        msg = (
            guard.violations[0]["message"]
            if guard.violations
            else "Blocked by execute_guard."
        )
        return _err_envelope(
            "GUARD_BLOCKED",
            msg,
            extra={
                "dry_run": dry_run,
                "executed": False,
                **guard.to_dict(),
                "ok": False,
            },
        )

      if dry_run and pid is None and port is None:
        return {
            "ok": True,
            "dry_run": True,
            "executed": False,
            "app_type": (
                execute_guard.normalize_app_type(app_type) if app_type else None
            ),
            "project_name": project_name or None,
            "design_name": design_name or None,
            **guard.to_dict(),
        }

      return await app_self._session_call(
          "execute_pyaedt",
          pid=pid,
          port=port,
          host=host,
          arguments={
              "code": code,
              "project_name": project_name,
              "design_name": design_name,
              "app_type": app_type,
              "dry_run": dry_run,
          },
          timeout=timeout,
      )

    specs: list[tuple[Callable[..., Any], dict[str, Any]]] = [
        (search_ansys_api, _ANN_READONLY),
        (get_ansys_api_detail, _ANN_READONLY),
        (recommend_control_path, _ANN_READONLY),
        (describe_environment, _ANN_READONLY),
        (inspect_edb, _ANN_READONLY),
        (list_aedt_sessions, _ANN_READONLY),
        (launch_aedt, _ANN_LAUNCH),
        (check_aedt_connection, _ANN_READONLY),
        (release_connection, _ANN_SAFE_IDEMPOTENT),
        (get_project_info, _ANN_READONLY),
        (open_project, _ANN_SAFE_MUTATE),
        (create_design, _ANN_SAFE_MUTATE),
        (create_hfss_design, _ANN_SAFE_MUTATE),
        (import_edb, _ANN_SAFE_MUTATE),
        (save_project, _ANN_SAFE_IDEMPOTENT),
        (close_projects, _ANN_SAFE_IDEMPOTENT),
        (archive_project, _ANN_SAFE_IDEMPOTENT),
        (list_setups, _ANN_READONLY),
        (create_setup, _ANN_SAFE_MUTATE),
        (add_sweep, _ANN_SAFE_MUTATE),
        (start_analysis, _ANN_SAFE_MUTATE),
        (get_analysis_status, _ANN_READONLY),
        (export_touchstone, _ANN_SAFE_IDEMPOTENT),
        (export_report_data, _ANN_SAFE_IDEMPOTENT),
        (export_image, _ANN_SAFE_IDEMPOTENT),
        (execute_pyaedt, _ANN_GUARDED_EXEC),
    ]

    registered: list[stdlib_mcp.RegisteredTool] = []
    for fn, annotations in specs:
      name = fn.__name__
      desc = inspect.getdoc(fn) or ""
      in_schema, out_schema = stdlib_mcp.build_tool_schemas(name, fn)
      registered.append(
          stdlib_mcp.RegisteredTool(
              name=name,
              description=desc,
              fn=fn,
              annotations=dict(annotations),
              input_schema=in_schema,
              output_schema=out_schema,
          )
      )
    return registered


def create_stdlib_server(
    app: AnsysSimulationMcpApp | None = None,
) -> stdlib_mcp.StdlibMcpServer:
  """Creates the stdlib JSON-RPC 2.0 server backed by `app`."""
  mcp_app = app or AnsysSimulationMcpApp()
  return stdlib_mcp.StdlibMcpServer(
      SERVER_NAME,
      version=SERVER_VERSION,
      instructions=INSTRUCTIONS,
      tools=mcp_app.build_tools(),
  )


def create_fastmcp_server(
    app: AnsysSimulationMcpApp | None = None,
) -> Any:
  """Creates the `FastMCP` server backed by `app` using the shared registry."""
  fastmcp_mod = importlib.import_module("mcp.server.fastmcp")
  types_mod = importlib.import_module("mcp.types")
  fastmcp_cls = getattr(fastmcp_mod, "FastMCP", None)
  if fastmcp_cls is None:
    raise ModuleNotFoundError(
        "mcp.server.fastmcp does not define FastMCP",
        name="mcp.server.fastmcp",
    )
  tool_annotations_cls = getattr(types_mod, "ToolAnnotations")

  mcp_app = app or AnsysSimulationMcpApp()
  fastmcp = fastmcp_cls(SERVER_NAME, instructions=INSTRUCTIONS)
  for tool in mcp_app.build_tools():
    ann = tool_annotations_cls(**tool.annotations)
    fastmcp.add_tool(
        tool.fn,
        name=tool.name,
        description=tool.description,
        annotations=ann,
        structured_output=True,
    )
  return fastmcp
