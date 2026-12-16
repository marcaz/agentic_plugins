"""Core 16-tool `sigrity-simulation` MCP server shared across transports.

Registers the discovery, environment/license, 26-app generic GUI/batch control,
async job lifecycle, and result-parser tools on a single `RegisteredTool`
table consumed identically by `StdlibMcpServer` (Day-0 zero-dependency stdio)
and `FastMCP` (when `mcp` is installed), with an extension hook for
`typed_tools`
in CL-7.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import importlib
import inspect
import os
import sys
from typing import Any

_USED_PACKAGE_IMPORTS = False
try:
  import app_registry  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import hosts  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import jobs  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import knowledge  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import license_preflight  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import script_guard  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import stdlib_mcp  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
except ImportError:
  if not _USED_PACKAGE_IMPORTS:
    raise

SERVER_NAME = "sigrity-simulation"
SERVER_VERSION = "1.0.0"

INSTRUCTIONS = (
    "Cadence Sigrity, Clarity 3D, Celsius, PowerTree, PSpice, and Allegro "
    "Extracta simulation MCP server covering all 26 Start Menu applications. "
    "Call recommend_control_path and search_sigrity_api first to verify CLI "
    "flags and live-verified Tcl/Python syntax. Call describe_environment and "
    "check_license before batch solves. Use dry_run=True to preview generated "
    "argv and scripts safely, and only terminate server-owned PIDs via "
    "cancel_job or close_app."
)

ANN_READONLY: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
ANN_SAFE_EXECUTE: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}
ANN_DESTRUCTIVE: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": True,
    "openWorldHint": False,
}


def ok_envelope(payload: dict[str, Any]) -> dict[str, Any]:
  """Ensures a successful tool response carries `ok: True`."""
  if "ok" in payload:
    return dict(payload)
  return {"ok": True, **payload}


def err_envelope(
    code: str,
    message: str,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Formats an actionable `{ok: False, error: {code, message}}` envelope."""
  out: dict[str, Any] = {
      "ok": False,
      "error": {"code": code, "message": message},
  }
  if extra:
    out.update(extra)
  return out


def log_stderr(message: str) -> None:
  """Writes server diagnostics strictly to `stderr` (never `stdout`)."""
  sys.stderr.write(f"[{SERVER_NAME}-mcp] {message}\n")
  sys.stderr.flush()


def _build_registry_license_fallback(
    registry: app_registry.AppRegistry,
    *,
    feature_filter: str = "",
) -> dict[str, Any]:
  """Lists registered Sigrity license suites with unknown seats when `lmstat` fails."""
  filt_low = feature_filter.strip().lower()
  seen: set[str] = set()
  features: list[dict[str, Any]] = []
  for spec in registry.apps:
    suite = spec.license_suite
    if not suite or suite in seen:
      continue
    seen.add(suite)
    if filt_low and filt_low not in suite.lower():
      continue
    features.append({
        "feature": suite,
        "issued": None,
        "in_use": None,
        "available": None,
        "seat_status": "unknown",
        "verified_seats": False,
    })
  if not features and feature_filter.strip():
    features.append({
        "feature": feature_filter.strip(),
        "issued": None,
        "in_use": None,
        "available": None,
        "seat_status": "unknown",
        "verified_seats": False,
    })
  return {
      "servers_up": None,
      "servers_down": None,
      "feature_count": len(features),
      "total_available_seats": None,
      "features": features,
      "feature_errors": [],
  }


def _try_load_typed_tools_module() -> Any | None:
  """Loads optional `typed_tools.py` (landed in CL-7) when present."""
  for mod_name in (
      "typed_tools",
  ):
    try:
      return importlib.import_module(mod_name)
    except ImportError:
      continue
  return None


class SigritySimulationMcpApp:
  """Holds injectable host/job/registry dependencies and builds MCP tools."""

  def __init__(
      self,
      *,
      host: hosts.ExecutionHost | None = None,
      host_router: hosts.HostRouter | None = None,
      registry: app_registry.AppRegistry | None = None,
      job_store: jobs.JobStore | None = None,
      knowledge_module: Any | None = None,
      fake_mode: bool | None = None,
  ) -> None:
    self.registry = registry or app_registry.load_registry()
    self.host_router = host_router or hosts.HostRouter(
        default_host=host, fake_mode=fake_mode
    )
    seed_host: hosts.ExecutionHost | None = host
    if seed_host is None and (fake_mode or hosts.is_fake_host_env_enabled()):
      seed_host = self.host_router.resolve(target="auto")
    self.job_store = job_store or jobs.JobStore(
        registry=self.registry, default_host=seed_host
    )
    self.knowledge_module = knowledge_module or knowledge

  def resolve_host(
      self, target: str = "auto", host: str = ""
  ) -> hosts.ExecutionHost:
    return self.host_router.resolve(target=target, host=host)

  def resolve_install_root(
      self, exec_host: hosts.ExecutionHost, install_dir: str = ""
  ) -> str:
    """Resolves the Sigrity install root on `exec_host` or uses default path."""
    if install_dir.strip():
      return install_dir.strip()
    _, selected = exec_host.detect_install_roots(explicit_install_dir="")
    if selected:
      return selected
    return (
        f"{hosts.LINUX_EDATOOLS_CADENCE_PARENT}/sigrity"
        if exec_host.os_kind == "linux"
        else "C:\\Cadence\\Sigrity"
    )

  def build_tools(self) -> list[stdlib_mcp.RegisteredTool]:
    """Builds the ordered tool registry for both `StdlibMcpServer` and `FastMCP`."""
    app_self = self

    async def search_sigrity_api(
        query: str = "",
        layer: str = "",
        solver: str = "",
        module: str = "",
        verified: str = "",
        limit: int = 8,
        include_stats: bool = False,
    ) -> dict[str, Any]:
      """Search Cadence Sigrity, Clarity 3D, Celsius, PowerTree, PSpice, and Extracta APIs."""
      try:
        res = await asyncio.to_thread(
            app_self.knowledge_module.search,
            query=query,
            layer=layer,
            solver=solver,
            module=module,
            verified=verified,
            limit=limit,
            include_stats=include_stats,
        )
        return res if isinstance(res, dict) else ok_envelope({"result": res})
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return err_envelope("SEARCH_ERROR", str(exc))

    scope_fn = getattr(app_self.knowledge_module, "search_scope_summary", None)
    try:
      scope = scope_fn() if callable(scope_fn) else ""
    except Exception:  # pylint: disable=broad-exception-caught
      scope = ""
    search_sigrity_api.__doc__ = (
        "Search Cadence Sigrity, Clarity 3D, Celsius, PowerTree, PSpice, and"
        " Extracta APIs"
        + (f" across {scope}" if scope else "")
        + ". Empty query browses by layer/solver/module/verified filters;"
        " layer='python' spans amm_python and clarity_python. limit is 1..50"
        " (default 8); include_stats adds counts_by_* dicts."
    )

    async def get_sigrity_api_detail(
        ids: list[str] | str,
        max_members: int = 200,
    ) -> dict[str, Any]:
      """Hydrate full untruncated Sigrity API records for 1..20 catalog IDs.

      Accepts a single ID or list of 1..20 row_id, card_id, or family_id values
      from search_sigrity_api (max_members 1..500, default 200). Returns full
      fields, card_members, sibling Tcl flag family_members, family_total_count,
      reference_files, and not_found_ids.
      """
      try:
        res = await asyncio.to_thread(
            app_self.knowledge_module.get_detail,
            ids=ids,
            max_members=max_members,
        )
        return res if isinstance(res, dict) else ok_envelope({"result": res})
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return err_envelope("DETAIL_ERROR", str(exc))

    async def recommend_control_path(
        task: str,
        solver: str = "",
        app: str = "",
        os: str = "",  # pylint: disable=redefined-outer-name
    ) -> dict[str, Any]:
      """Recommend ranked Sigrity MCP tools, batch CLI flags, and solver traps for a task."""
      try:
        res = await asyncio.to_thread(
            app_self.knowledge_module.recommend,
            task=task,
            solver=solver,
            app=app,
            os=os,
        )
        return res if isinstance(res, dict) else ok_envelope({"result": res})
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return err_envelope("RECOMMEND_ERROR", str(exc))

    async def describe_environment(
        target: str = "auto",
        host: str = "",
        install_dir: str = "",
        include_processes: bool = True,
    ) -> dict[str, Any]:
      """Inspect target OS, detected Sigrity install roots, lmutil path, and solver processes."""
      try:
        exec_host = app_self.resolve_host(target=target, host=host)
        probe = await asyncio.to_thread(
            exec_host.probe_environment,
            install_dir=install_dir,
            include_processes=include_processes,
        )
        return ok_envelope({
            "target": (target or "auto").strip().lower(),
            "registered_app_count": len(app_self.registry.apps),
            **probe,
        })
      except hosts.HostError as exc:
        return err_envelope(exc.code, exc.message)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return err_envelope("ENVIRONMENT_ERROR", str(exc))

    async def check_license(
        target: str = "auto",
        feature: str = "",
        app: str = "",
        host: str = "",
        install_dir: str = "",
        timeout: float = 30.0,
    ) -> dict[str, Any]:
      """Query read-only FlexLM seat availability via the Sigrity install's lmutil lmstat."""
      try:
        eff_feature = feature.strip()
        resolved_app_name = ""
        if app.strip():
          spec = app_self.registry.resolve(app)
          resolved_app_name = spec.name
          if not eff_feature and spec.license_suite:
            eff_feature = spec.license_suite

        exec_host = app_self.resolve_host(target=target, host=host)
        _, selected_root = await asyncio.to_thread(
            exec_host.detect_install_roots,
            explicit_install_dir=install_dir,
        )
        if not selected_root:
          return err_envelope(
              "INSTALL_NOT_FOUND",
              "No Sigrity installation root detected on target host; pass"
              " install_dir or set SIGRITY_INSTALL_DIR"
              ".",
          )

        lm_info = await asyncio.to_thread(
            exec_host.discover_lmutil, selected_root
        )
        lmutil_exe = lm_info.get("lmutil_path")
        lmutil_source = lm_info.get("lmutil_source")
        lmutil_reason = lm_info.get("lmutil_reason")

        exec_res: hosts.HostExecResult | None = None
        lmstat_err_kind = ""
        lmstat_err_detail = ""
        lmstat_rc: int | None = None

        if not lmutil_exe:
          lmstat_err_kind = "lmutil_not_found"
          lmstat_err_detail = hosts.redact_license_endpoint(
              str(
                  lmutil_reason
                  or "lmutil executable was not found on target host."
              )
          )
        else:
          preflight = await asyncio.to_thread(
              exec_host.check_license_tcp_preflight
          )
          if not preflight.ok:
            fallback = _build_registry_license_fallback(
                app_self.registry, feature_filter=eff_feature
            )
            return err_envelope(
                license_preflight.ERROR_CODE_LICENSE_UNREACHABLE,
                preflight.error_message,
                extra={
                    "target": (target or "auto").strip().lower(),
                    "app": resolved_app_name,
                    "feature_filter": eff_feature,
                    "lmutil_path": lmutil_exe,
                    "lmutil_source": lmutil_source,
                    "lmutil_reason": lmutil_reason,
                    "license_source": "tcp_preflight",
                    "lmstat_status": "LICENSE_UNREACHABLE",
                    "lmstat_succeeded": False,
                    "verified_seats": False,
                    "seat_status": "unknown",
                    "rc": None,
                    "warnings": [preflight.error_message],
                    **preflight.to_error_details(),
                    **fallback,
                },
            )
          try:
            exec_res = await asyncio.to_thread(
                exec_host.run_lmstat,
                str(lmutil_exe),
                feature=eff_feature,
                timeout=timeout,
            )
            lmstat_rc = exec_res.rc
          except hosts.HostError as lm_exc:
            lmstat_err_kind = "host_exec_error"
            lmstat_err_detail = hosts.redact_license_endpoint(
                f"{lm_exc.code}: {lm_exc.message}"
            )

        if exec_res is not None:
          combined = "\n".join(
              p for p in (exec_res.stdout, exec_res.stderr) if p
          )
          parsed = hosts.parse_lmstat_output(
              combined, feature_filter=eff_feature
          )
          lmstat_succeeded = not exec_res.timed_out and (
              parsed["servers_up"] > 0
              or parsed["feature_count"] > 0
              or (
                  bool(parsed["feature_errors"])
                  and not parsed["server_errors"]
                  and parsed["servers_down"] == 0
                  and exec_res.rc == 0
              )
          )
          if lmstat_succeeded:
            warnings_ok: list[str] = []
            if parsed["server_errors"]:
              warnings_ok.append(
                  "One or more secondary license servers reported an error: "
                  + "; ".join(parsed["server_errors"])
              )
            return ok_envelope({
                "target": (target or "auto").strip().lower(),
                "app": resolved_app_name,
                "feature_filter": eff_feature,
                "lmutil_path": lmutil_exe,
                "lmutil_source": lmutil_source,
                "lmutil_reason": None,
                "license_source": "lmstat",
                "lmstat_status": "OK",
                "verified_seats": True,
                "seat_status": "verified",
                "rc": exec_res.rc,
                "warnings": warnings_ok,
                **parsed,
            })

          raw_msg = (
              "; ".join(parsed["server_errors"])
              if parsed["server_errors"]
              else (exec_res.stderr or exec_res.stdout).strip()
          )
          redacted_msg = hosts.redact_license_endpoint(
              raw_msg
              or "lmstat returned no verified license server or seat data."
          )
          if exec_res.timed_out:
            lmstat_err_kind = "timeout"
          elif "winsock" in redacted_msg.lower():
            lmstat_err_kind = "winsock_host_lookup_failed"
          elif "cannot connect" in redacted_msg.lower():
            lmstat_err_kind = "server_unreachable"
          elif "cannot find license file" in redacted_msg.lower():
            lmstat_err_kind = "license_file_not_configured"
          else:
            lmstat_err_kind = "lmstat_command_failed"
          lmstat_err_detail = f"rc={exec_res.rc}: {redacted_msg}"

        fallback = _build_registry_license_fallback(
            app_self.registry, feature_filter=eff_feature
        )
        warn_text = (
            "FlexLM seat counts could not be verified via lmutil lmstat"
            f" ({lmstat_err_detail}); seat fields are null/unknown."
        )
        return ok_envelope({
            "target": (target or "auto").strip().lower(),
            "app": resolved_app_name,
            "feature_filter": eff_feature,
            "lmutil_path": lmutil_exe,
            "lmutil_source": lmutil_source,
            "lmutil_reason": lmutil_reason,
            "license_source": "speedxp_registry_fallback",
            "lmstat_status": "LMSTAT_FAILED",
            "lmstat_error": {
                "code": "LMSTAT_FAILED",
                "kind": lmstat_err_kind or "lmstat_failed",
                "message": lmstat_err_detail,
                "rc": lmstat_rc,
            },
            "lmstat_fallback_reason": lmstat_err_detail,
            "verified_seats": False,
            "seat_status": "unknown",
            "rc": lmstat_rc,
            "warnings": [warn_text],
            **fallback,
        })
      except (app_registry.AppRegistryError, hosts.HostError) as exc:
        return err_envelope(exc.code, exc.message)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return err_envelope("LICENSE_CHECK_ERROR", str(exc))

    async def list_apps(
        category: str = "",
        batch_capable: bool | None = None,
        cli_family: str = "",
        mode: str = "",
        language: str = "",
    ) -> dict[str, Any]:
      """List the 26 Start Menu Sigrity applications and filter by group, mode, or CLI family."""
      try:
        matched = app_self.registry.filter_apps(
            category=category,
            batch_capable=batch_capable,
            cli_family=cli_family,
            mode=mode,
            language=language,
        )
        return ok_envelope({
            "total_registered": len(app_self.registry.apps),
            "match_count": len(matched),
            "apps": [spec.to_dict() for spec in matched],
        })
      except app_registry.AppRegistryError as exc:
        return err_envelope(exc.code, exc.message)

    async def launch_app(
        app: str,
        mode: str = "gui",
        dry_run: bool = False,
        args: list[str] | None = None,
        work_dir: str = "",
        allow_concurrent: bool = False,
        queue_timeout: float = 30.0,
        capture_screenshot: bool = False,
        screenshot_delay: float = 4.0,
        target: str = "auto",
        host: str = "",
        install_dir: str = "",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
      """Launch any of the 26 Sigrity apps in GUI (Session 1) or headless batch mode."""
      try:
        extra_args = [str(a) for a in args or ()]
        if extra_args:
          cli_guard = script_guard.inspect_cli_args(
              extra_args, work_dir=work_dir
          )
          if cli_guard.blocked:
            first = cli_guard.violations[0]
            return err_envelope(
                str(first.get("code") or "BLOCKED_CLI_ARGS"),
                str(first.get("message") or "CLI arguments blocked."),
                extra={"guard": cli_guard.to_dict()},
            )

        if dry_run:
          preview_os = (
              "linux"
              if (target or "").strip().lower() == "linux"
              else "windows"
          )
          preview_root = install_dir.strip() or (
              f"{hosts.LINUX_EDATOOLS_CADENCE_PARENT}/sigrity"
              if preview_os == "linux"
              else "C:\\Cadence\\Sigrity"
          )
          spec, norm_mode, argv = app_self.registry.build_launch_argv(
              app,
              mode=mode,
              install_root=preview_root,
              os_kind=preview_os,
              extra_args=extra_args,
          )
          return ok_envelope({
              "dry_run": True,
              "app": spec.name,
              "app_key": spec.key,
              "mode": norm_mode,
              "cli_family": spec.cli_family,
              "argv": argv,
              "command_line": hosts.quote_windows_cmdline(argv),
          })

        exec_host = app_self.resolve_host(target=target, host=host)
        eff_root = await asyncio.to_thread(
            app_self.resolve_install_root, exec_host, install_dir
        )
        spec, norm_mode, argv = app_self.registry.build_launch_argv(
            app,
            mode=mode,
            install_root=eff_root,
            os_kind=exec_host.os_kind,
            extra_args=extra_args,
        )
        rec = await asyncio.to_thread(
            app_self.job_store.register_and_launch,
            spec=spec,
            norm_mode=norm_mode,
            argv=argv,
            host=exec_host,
            work_dir=work_dir,
            allow_concurrent=allow_concurrent,
            queue_timeout=queue_timeout,
            capture_screenshot=capture_screenshot,
            screenshot_delay=screenshot_delay,
            timeout=timeout,
        )
        return ok_envelope({
            "dry_run": False,
            "job_id": rec.job_id,
            "pid": rec.pid,
            "status": rec.status,
            "app": spec.name,
            "app_key": spec.key,
            "mode": norm_mode,
            "cli_family": spec.cli_family,
            "argv": rec.argv,
            "work_dir": rec.work_dir,
            "screenshot_path": rec.screenshot_path,
            "warnings": rec.warnings,
        })
      except (
          app_registry.AppRegistryError,
          hosts.HostError,
          jobs.JobError,
      ) as exc:
        extra_details = (
            exc.details if isinstance(exc, hosts.HostError) else None
        )
        return err_envelope(exc.code, exc.message, extra=extra_details)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return err_envelope("LAUNCH_ERROR", str(exc))

    async def run_app_script(
        app: str,
        script: str = "",
        language: str = "tcl",
        dry_run: bool = False,
        cli_args: list[str] | None = None,
        input_files: list[str] | None = None,
        auto_append_exit: bool = True,
        blocking: bool = True,
        allow_concurrent: bool = False,
        queue_timeout: float = 30.0,
        target: str = "auto",
        host: str = "",
        install_dir: str = "",
        timeout: float = 300.0,
    ) -> dict[str, Any]:
      """Validate and run a Tcl, Python, JSON, or CLI batch script against a Sigrity app."""
      try:
        extra_cli = [str(a) for a in cli_args or ()]
        stageable_inputs = [str(f) for f in input_files or ()]
        orig_language = language
        ext = app_registry.script_extension_for_language(orig_language)
        preview_os = (
            "linux" if (target or "").strip().lower() == "linux" else "windows"
        )
        preview_work_dir = (
            "/tmp/sigrity_mcp/dry_run"
            if preview_os == "linux"
            else f"{hosts.WINDOWS_WORK_ROOT}\\dry_run"
        )
        preview_script_path = (
            f"{preview_work_dir}/run_script{ext}"
            if preview_os == "linux"
            else f"{preview_work_dir}\\run_script{ext}"
        )
        preview_root = install_dir.strip() or (
            f"{hosts.LINUX_EDATOOLS_CADENCE_PARENT}/sigrity"
            if preview_os == "linux"
            else "C:\\Cadence\\Sigrity"
        )

        spec, norm_lang, prepared_script, preview_argv, prep_warnings = (
            app_self.registry.prepare_script_and_argv(
                app,
                script=script,
                language=orig_language,
                script_path=preview_script_path,
                install_root=preview_root,
                os_kind=preview_os,
                cli_args=extra_cli,
                input_files=stageable_inputs,
                work_dir=preview_work_dir,
                auto_append_exit=auto_append_exit,
            )
        )
        ext = app_registry.script_extension_for_language(norm_lang)

        guard_res = script_guard.inspect_script(
            prepared_script,
            language=norm_lang,
            cli_args=extra_cli,
            work_dir=preview_work_dir,
        )
        if guard_res.blocked:
          first = guard_res.violations[0]
          return err_envelope(
              str(first.get("code") or "SCRIPT_BLOCKED"),
              str(first.get("message") or "Script rejected by script_guard."),
              extra={
                  "app": spec.name,
                  "language": norm_lang,
                  "guard": guard_res.to_dict(),
              },
          )

        if dry_run:
          return ok_envelope({
              "dry_run": True,
              "app": spec.name,
              "app_key": spec.key,
              "language": norm_lang,
              "cli_family": spec.cli_family,
              "argv": preview_argv,
              "command_line": hosts.quote_windows_cmdline(preview_argv),
              "script": prepared_script,
              "guard": guard_res.to_dict(),
              "warnings": prep_warnings,
          })

        exec_host = app_self.resolve_host(target=target, host=host)
        eff_root = await asyncio.to_thread(
            app_self.resolve_install_root, exec_host, install_dir
        )

        def _prepare_for_real_script_path(
            real_script_path: str,
        ) -> tuple[str, list[str]]:
          sep = "/" if exec_host.os_kind == "linux" else "\\"
          norm_sp = real_script_path.replace("\\" if sep == "/" else "/", sep)
          real_work_dir = (
              norm_sp[: norm_sp.rfind(sep)] if sep in norm_sp else ""
          )
          _, _, built_script, built_argv, _ = (
              app_self.registry.prepare_script_and_argv(
                  spec,
                  script=script,
                  language=orig_language,
                  script_path=real_script_path,
                  install_root=eff_root,
                  os_kind=exec_host.os_kind,
                  cli_args=extra_cli,
                  input_files=stageable_inputs,
                  work_dir=real_work_dir,
                  auto_append_exit=auto_append_exit,
              )
          )
          return built_script, built_argv

        rec = await asyncio.to_thread(
            app_self.job_store.execute_script_job,
            spec=spec,
            norm_lang=norm_lang,
            prepared_script=prepared_script,
            script_ext=ext,
            argv_builder=lambda sp: _prepare_for_real_script_path(sp)[1],
            script_builder=lambda sp: _prepare_for_real_script_path(sp)[0],
            host=exec_host,
            input_files=stageable_inputs,
            blocking=blocking,
            allow_concurrent=allow_concurrent,
            queue_timeout=queue_timeout,
            warnings=prep_warnings,
            timeout=timeout,
        )
        if blocking and rec.status == "FAILED":
          diag = rec.diagnosis or {}
          return err_envelope(
              str(diag.get("diagnosis_code") or "BATCH_EXECUTION_FAILED"),
              str(
                  diag.get("diagnosis_message")
                  or f"{spec.name} batch script failed with rc={rec.rc}."
              ),
              extra=rec.to_result_dict(include_logs=True),
          )
        return ok_envelope({
            "dry_run": False,
            **rec.to_result_dict(include_logs=True),
        })
      except (
          app_registry.AppRegistryError,
          hosts.HostError,
          jobs.JobError,
      ) as exc:
        extra_details = (
            exc.details if isinstance(exc, hosts.HostError) else None
        )
        return err_envelope(exc.code, exc.message, extra=extra_details)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return err_envelope("RUN_SCRIPT_ERROR", str(exc))

    async def capture_app_window(
        app: str = "",
        window_title: str = "",
        pid: int | None = None,
        job_id: str = "",
        output_path: str = "",
        delay_seconds: float = 0.0,
        target: str = "auto",
        host: str = "",
        timeout: float = 30.0,
    ) -> dict[str, Any]:
      """Capture a downscaled PNG screenshot of a Session 1 Sigrity GUI window."""
      try:
        eff_pid = pid
        eff_title = window_title.strip()
        fallback_title = ""
        exe_name = ""
        resolved_app_name = ""

        if job_id.strip():
          rec = app_self.job_store.get_job(job_id)
          eff_pid = eff_pid if eff_pid is not None else rec.pid
          resolved_app_name = rec.app_name
          exec_host = rec.host
        else:
          exec_host = app_self.resolve_host(target=target, host=host)

        if app.strip():
          spec = app_self.registry.resolve(app)
          resolved_app_name = spec.name
          exe_name = os.path.basename(spec.gui_exe_rel.replace("\\", "/"))
          fallback_title = spec.gui_window_title
          if not eff_title:
            eff_title = spec.gui_window_title
          if eff_pid is None:
            eff_pid = app_self.job_store.find_running_pid_for_app(spec.key)

        if eff_pid is not None and int(eff_pid) <= 0:
          return err_envelope(
              "INVALID_ARGUMENT", "pid must be a positive integer."
          )

        cap = await asyncio.to_thread(
            exec_host.capture_window,
            pid=eff_pid,
            window_title=eff_title,
            fallback_window_title=fallback_title,
            exe_name=exe_name,
            local_output_path=output_path.strip(),
            delay_seconds=delay_seconds,
            timeout=timeout,
        )
        if not cap.get("ok", True) or not cap.get("matched", True):
          warnings_list = list(cap.get("warnings") or [])
          msg = (
              str(warnings_list[0])
              if warnings_list
              else "No matching Session 1 application window found."
          )
          extra_payload = {
              "app": resolved_app_name,
              "job_id": job_id.strip(),
              **cap,
          }
          extra_payload.pop("ok", None)
          return err_envelope("WINDOW_NOT_FOUND", msg, extra=extra_payload)
        return ok_envelope({
            "app": resolved_app_name,
            "job_id": job_id.strip(),
            **cap,
        })
      except (
          app_registry.AppRegistryError,
          hosts.HostError,
          jobs.JobError,
      ) as exc:
        extra_details = (
            exc.details if isinstance(exc, hosts.HostError) else None
        )
        return err_envelope(exc.code, exc.message, extra=extra_details)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return err_envelope("CAPTURE_ERROR", str(exc))

    async def close_app(
        app: str = "",
        pid: int | None = None,
        job_id: str = "",
        target: str = "auto",
        host: str = "",
        timeout: float = 30.0,
    ) -> dict[str, Any]:
      """Close a Sigrity application process strictly owned by this MCP server."""
      del target, host
      try:
        res = await asyncio.to_thread(
            app_self.job_store.close_owned_app,
            app=app,
            pid=pid,
            job_id=job_id,
            timeout=timeout,
        )
        return ok_envelope(res)
      except (
          app_registry.AppRegistryError,
          hosts.HostError,
          jobs.JobError,
      ) as exc:
        extra_details = (
            exc.details if isinstance(exc, hosts.HostError) else None
        )
        return err_envelope(exc.code, exc.message, extra=extra_details)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return err_envelope("CLOSE_ERROR", str(exc))

    async def list_jobs(
        status: str = "",
        app: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
      """List active and completed jobs tracked by this MCP server."""
      try:
        items = await asyncio.to_thread(
            app_self.job_store.list_jobs,
            status=status,
            app=app,
            limit=limit,
        )
        return ok_envelope({
            "job_count": len(items),
            "jobs": items,
        })
      except (app_registry.AppRegistryError, jobs.JobError) as exc:
        return err_envelope(exc.code, exc.message)

    async def get_job_status(job_id: str) -> dict[str, Any]:
      """Return live status, PID, return code, and timing for a server job."""
      try:
        rec = await asyncio.to_thread(app_self.job_store.get_job, job_id)
        return ok_envelope(rec.to_summary_dict())
      except jobs.JobError as exc:
        return err_envelope(exc.code, exc.message)

    async def get_job_result(
        job_id: str, include_logs: bool = True
    ) -> dict[str, Any]:
      """Return full execution result, solver diagnosis, and logs for a server job."""
      try:
        rec = await asyncio.to_thread(app_self.job_store.get_job, job_id)
        return ok_envelope(rec.to_result_dict(include_logs=include_logs))
      except jobs.JobError as exc:
        return err_envelope(exc.code, exc.message)

    async def cancel_job(job_id: str, timeout: float = 30.0) -> dict[str, Any]:
      """Cancel a server-owned job after verifying PID and workdir token ownership."""
      try:
        res = await asyncio.to_thread(
            app_self.job_store.cancel_job, job_id, timeout=timeout
        )
        return ok_envelope(res)
      except (hosts.HostError, jobs.JobError) as exc:
        return err_envelope(exc.code, exc.message)

    async def fetch_job_files(
        job_id: str,
        local_dir: str = "",
        patterns: list[str] | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
      """Download solver output artifacts from a job workdir into a local directory."""
      try:
        res = await asyncio.to_thread(
            app_self.job_store.fetch_job_files,
            job_id,
            local_dir=local_dir,
            patterns=patterns,
            timeout=timeout,
        )
        return ok_envelope(res)
      except (hosts.HostError, jobs.JobError) as exc:
        return err_envelope(exc.code, exc.message)

    async def parse_result(
        path: str = "",
        kind: str = "generic",
        job_id: str = "",
        log_text: str = "",
        rc: int = 0,
    ) -> dict[str, Any]:
      """Parse solver return codes/logs, Touchstone .sNp, PowerDC CSVs, .spd headers, or XML."""
      try:
        eff_log = log_text
        eff_rc: int | None = rc
        eff_status: str | None = None
        job_host: hosts.ExecutionHost | None = None
        if job_id.strip():
          rec = app_self.job_store.get_job(job_id)
          job_host = rec.host
          eff_status = rec.status
          if not eff_log and not path.strip():
            eff_log = "\n".join(
                p for p in (rec.stdout, rec.stderr, rec.workdir_log) if p
            )
            if rc == 0:
              eff_rc = rec.rc

        def _load_text(file_path: str) -> str:
          if os.path.isfile(file_path):
            with open(file_path, "r", encoding="utf-8", errors="replace") as fp:
              return fp.read()
          target_host = job_host or app_self.resolve_host(target="auto")
          return target_host.read_text_file(file_path)

        res = await asyncio.to_thread(
            parsers.parse_result_payload,
            path=path,
            kind=kind,
            job_id=job_id,
            log_text=eff_log,
            rc=eff_rc,
            status=eff_status,
            text_loader=_load_text,
        )
        return res
      except (hosts.HostError, jobs.JobError) as exc:
        return err_envelope(exc.code, exc.message)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return err_envelope("PARSE_ERROR", str(exc))

    specs: list[tuple[Callable[..., Any], dict[str, Any]]] = [
        (search_sigrity_api, ANN_READONLY),
        (get_sigrity_api_detail, ANN_READONLY),
        (recommend_control_path, ANN_READONLY),
        (describe_environment, ANN_READONLY),
        (check_license, ANN_READONLY),
        (list_jobs, ANN_READONLY),
        (get_job_status, ANN_READONLY),
        (get_job_result, ANN_READONLY),
        (cancel_job, ANN_DESTRUCTIVE),
        (fetch_job_files, ANN_SAFE_EXECUTE),
        (parse_result, ANN_READONLY),
        (list_apps, ANN_READONLY),
        (launch_app, ANN_SAFE_EXECUTE),
        (run_app_script, ANN_SAFE_EXECUTE),
        (capture_app_window, ANN_READONLY),
        (close_app, ANN_DESTRUCTIVE),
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

    typed_mod = _try_load_typed_tools_module()
    if typed_mod is not None:
      builder = getattr(typed_mod, "build_typed_tools", None)
      if callable(builder):
        extra_tools = builder(self)
        for item in extra_tools:
          if isinstance(item, stdlib_mcp.RegisteredTool):
            registered.append(item)
          elif isinstance(item, tuple) and len(item) == 2:
            t_fn, t_ann = item
            t_name = t_fn.__name__
            t_desc = inspect.getdoc(t_fn) or ""
            t_in, t_out = stdlib_mcp.build_tool_schemas(t_name, t_fn)
            registered.append(
                stdlib_mcp.RegisteredTool(
                    name=t_name,
                    description=t_desc,
                    fn=t_fn,
                    annotations=dict(t_ann),
                    input_schema=t_in,
                    output_schema=t_out,
                )
            )
    return registered


def create_stdlib_server(
    app: SigritySimulationMcpApp | None = None,
) -> stdlib_mcp.StdlibMcpServer:
  """Creates the stdlib JSON-RPC 2.0 server backed by `app`."""
  mcp_app = app or SigritySimulationMcpApp()
  return stdlib_mcp.StdlibMcpServer(
      SERVER_NAME,
      version=SERVER_VERSION,
      instructions=INSTRUCTIONS,
      tools=mcp_app.build_tools(),
  )


def create_fastmcp_server(
    app: SigritySimulationMcpApp | None = None,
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

  mcp_app = app or SigritySimulationMcpApp()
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
