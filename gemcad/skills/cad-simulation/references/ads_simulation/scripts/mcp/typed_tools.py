"""Typed core-workflow MCP tools (`CL-A3`) for the `ads-simulation` server.

Registers 12 domain-typed tools on `AdsSimulationMcpApp` (6 solver/model/audit
tools + 6 guarded vendor-MCP workflow wrappers):
  1. `run_circuit_netlist` — `hpeesofsim` circuit netlist execution (`.ds`
  output)
  2. `run_momentum_batch` — `adsMomWrapper` mesh (`-O -M`) or 3D solve (`-O
  -3D`)
  3. `parse_dataset` — binary/ASCII `.ds` and CITIfile `.afs`/`.cti` parser
  4. `touchstone_audit` — `.sNp` passivity, reciprocity, DC & Nyquist auditor
  5. `linecalc_compute` — analytical + `hpeesofsim`-verified transmission lines
  6. `spice_model_generate` — passive broadband `.ckt` macromodel synthesis
  7. `ads_search_docs` — offline Keysight ADS API search & page retrieval
  8. `ads_workspace_summary` — ADS DE session discovery & workspace summary
  9. `ads_execute_python` — `script_guard`-enforced ADS DE Python execution
 10. `xxpro_inspect_project` — SIPro/PIPro/RFPro project & net inspection
 11. `xxpro_configure_analysis` — SIPro/PIPro/RFPro analysis setup (`dry_run`)
 12. `xxpro_run_analysis` — SIPro/PIPro/RFPro EM solve & status (`dry_run`)
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import pathlib
import re
from typing import Any

if __package__:
  from . import app_registry
  from . import hosts
  from . import jobs
  from . import script_guard
  from . import stdlib_mcp
  from . import typed_parsers
  from . import vendor_proxy
  from .templates import solvers_and_models as templates
else:
  import app_registry  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import hosts  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import jobs  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import script_guard  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import stdlib_mcp  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import typed_parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import vendor_proxy  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  from templates import solvers_and_models as templates  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

_INCLUDE_RE = re.compile(
    r'^\s*#\s*include\s+(?:"([^"]+)"|\'([^\']+)\'|(\S+))',
    re.IGNORECASE,
)

_XXPRO_ANALYSIS_TYPE_MAP: dict[str, str] = {
    "sipro": "PASI",
    "pasi": "PASI",
    "pa_si": "PASI",
    "pipro": "PAAC",
    "paac": "PAAC",
    "pipro_ac": "PAAC",
    "pipro_dc": "PADC",
    "padc": "PADC",
    "dcir": "PADC",
    "pdna": "PDNA",
    "rfpro": "FEM",
    "fem": "FEM",
    "mom": "MOM",
}


def _typed_ok(
    *,
    job_id: str = "",
    result: Mapping[str, Any] | None = None,
    files: Sequence[Any] = (),
    warnings: Sequence[str] = (),
    dry_run: bool | None = None,
    host_resolved: bool | None = None,
) -> dict[str, Any]:
  """Builds the canonical CL-A3 `ok: True` response envelope."""
  out: dict[str, Any] = {
      "ok": True,
      "job_id": job_id,
      "result": dict(result or {}),
      "files": list(files),
      "warnings": list(warnings),
  }
  if dry_run is not None:
    out["dry_run"] = bool(dry_run)
  if host_resolved is not None:
    out["host_resolved"] = bool(host_resolved)
  return out


def _dry_run_vendor_preview(
    app: Any,
    *,
    result: Mapping[str, Any],
    target: str,
    host: str,
    install_dir: str,
) -> dict[str, Any]:
  """Builds a `dry_run=True` preview response for vendor-MCP typed tools."""
  try:
    ctx, _ = hosts.resolve_execution_context(
        app.router,
        target=target,
        host=host,
        install_dir=install_dir,
        dry_run=True,
    )
  except hosts.HostError as exc:
    return _typed_err(exc.code, exc.message, dry_run=True)
  warnings = [ctx.warning] if ctx.warning else []
  return _typed_ok(
      job_id="",
      result=result,
      warnings=warnings,
      dry_run=True,
      host_resolved=ctx.host_resolved,
  )


def _typed_err(
    code: str,
    message: str,
    *,
    job_id: str = "",
    result: Mapping[str, Any] | None = None,
    files: Sequence[Any] = (),
    warnings: Sequence[str] = (),
    dry_run: bool | None = None,
    error_extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds the canonical CL-A3 `ok: False` structured error envelope."""
  err_obj: dict[str, Any] = {"code": code, "message": message}
  if error_extra:
    err_obj.update(error_extra)
  out: dict[str, Any] = {
      "ok": False,
      "job_id": job_id,
      "result": dict(result or {}),
      "files": list(files),
      "warnings": list(warnings),
      "error": err_obj,
  }
  if dry_run is not None:
    out["dry_run"] = bool(dry_run)
  return out


def _read_input_bytes(
    app: Any,
    raw_path: str,
    *,
    target: str = "auto",
    host: str = "",
) -> bytes:
  """Reads input bytes from local disk if present, else via `exec_host`."""
  cleaned = (raw_path or "").strip()
  if not cleaned:
    raise hosts.HostError("MISSING_PATH", "Input file path must not be empty.")
  if ".." in cleaned.replace("\\", "/").split("/"):
    raise templates.TemplateError(
        "SCRIPT_GUARD_BLOCKED",
        f"Parent-directory traversal (`..`) is prohibited in {raw_path!r}.",
    )
  local_p = pathlib.Path(cleaned)
  if local_p.is_file():
    return local_p.read_bytes()
  exec_host = app.router.select(target, host)
  return exec_host.read_bytes(cleaned)


def _collect_project_dir_files(
    app: Any,
    project_dir: str,
    *,
    target: str = "auto",
    host: str = "",
) -> dict[str, bytes]:
  """Reads Momentum project input files without mutating `project_dir`."""
  cleaned = (project_dir or "").strip()
  if not cleaned:
    raise templates.TemplateError(
        "MISSING_PROJECT_DIR", "`project_dir` must be a non-empty path."
    )
  guard_res = script_guard.inspect_cli_args([cleaned])
  if not guard_res.ok:
    first = guard_res.violations[0]
    raise templates.TemplateError(
        "SCRIPT_GUARD_BLOCKED",
        first.message,
        extra={"guard": guard_res.to_dict()},
    )

  staged: dict[str, bytes] = {}
  local_d = pathlib.Path(cleaned)
  if local_d.is_dir():
    for fp in sorted(local_d.rglob("*")):
      if not fp.is_file() or fp.name.startswith(".ads_"):
        continue
      if fp.stat().st_size > 64 * 1024 * 1024:
        continue
      rel = str(fp.relative_to(local_d)).replace("\\", "/")
      staged[rel] = fp.read_bytes()
    if not staged:
      raise templates.TemplateError(
          "MISSING_PROJECT_FILES",
          f"Momentum `project_dir` {project_dir!r} contains no files.",
      )
    return staged

  exec_host = app.router.select(target, host)
  if not exec_host.path_exists(cleaned):
    raise hosts.HostError(
        "FILE_NOT_FOUND",
        f"Momentum project directory does not exist: {project_dir!r}.",
    )
  remote_items = exec_host.list_files(cleaned)
  for item in remote_items:
    rel = str(item.get("rel_path") or item.get("name") or "").replace("\\", "/")
    full_p = str(item.get("path") or "")
    sz = int(item.get("size_bytes") or 0)
    if not rel or not full_p or sz > 64 * 1024 * 1024:
      continue
    staged[rel] = exec_host.read_bytes(full_p)
  if not staged:
    raise templates.TemplateError(
        "MISSING_PROJECT_FILES",
        f"Momentum `project_dir` {project_dir!r} contains no readable files.",
    )
  return staged


def _execute_template_plan(
    app: Any,
    plan: templates.TemplatePlan,
    *,
    dry_run: bool,
    wait: bool = True,
    timeout: float = 120.0,
    allow_concurrent: bool = False,
    queue_timeout: float = 30.0,
    target: str = "auto",
    host: str = "",
    install_dir: str = "",
) -> tuple[
    dict[str, Any] | None, jobs.JobRecord | None, hosts.ExecutionHost | None
]:
  """Resolves `argv`, handles `dry_run`, or spawns and waits for `plan`."""
  try:
    spec = app.registry.resolve(plan.app_key)
    ctx, _ = hosts.resolve_execution_context(
        app.router,
        target=target,
        host=host,
        install_dir=install_dir,
        dry_run=dry_run,
    )
    preview_script = (
        hosts.join_os_path(ctx.os_family, "<job_workdir>", plan.script_filename)
        if plan.script_filename
        else ""
    )
    preview_argv = app.registry.build_script_command(
        spec,
        ctx.install_root,
        preview_script,
        language=plan.language,
        extra_args=plan.cli_args,
        os_family=ctx.os_family,
    )
  except (app_registry.AppRegistryError, hosts.HostError) as exc:
    return (
        _typed_err(
            exc.code,
            exc.message,
            warnings=plan.warnings,
            dry_run=dry_run,
        ),
        None,
        None,
    )

  if dry_run:
    warnings = list(plan.warnings)
    if ctx.warning:
      warnings.append(ctx.warning)
    preview_res: dict[str, Any] = {
        "tool": plan.tool_name,
        "app": spec.key,
        "app_name": spec.name,
        "language": plan.language,
        "command": preview_argv,
        "staged_files": sorted(plan.staged_files.keys()),
        "expected_outputs": list(plan.expected_outputs),
        **plan.metadata,
    }
    return (
        _typed_ok(
            job_id="",
            result=preview_res,
            files=[],
            warnings=warnings,
            dry_run=True,
            host_resolved=ctx.host_resolved,
        ),
        None,
        ctx.exec_host,
    )

  exec_host = ctx.exec_host
  install_root = ctx.install_root
  assert exec_host is not None

  try:
    queued_pids = app.job_store.wait_for_solver_slot(
        exec_host,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
    )
    argv = app.registry.build_script_command(
        spec,
        install_root,
        plan.script_filename,
        language=plan.language,
        extra_args=plan.cli_args,
        os_family=exec_host.os_family,
    )
    rec = app.job_store.create_and_spawn_job(
        exec_host=exec_host,
        spec=spec,
        argv=argv,
        install_root=install_root,
        mode="headless",
        language=plan.language,
        target=target,
        host_alias=host,
        staged_files=plan.staged_files,
        queued_behind_pids=queued_pids,
    )
    if wait:
      rec = app.job_store.wait_for_job(rec.job_id, timeout_sec=timeout)
  except (jobs.JobStoreError, hosts.HostError) as exc:
    extra_details = exc.details if isinstance(exc, hosts.HostError) else None
    err_payload = _typed_err(
        exc.code,
        exc.message,
        warnings=plan.warnings,
        dry_run=False,
        error_extra=extra_details,
    )
    if extra_details:
      err_payload.update(extra_details)
    return (
        err_payload,
        None,
        exec_host,
    )
  return None, rec, exec_host


def _verify_completed_job(
    app: Any,
    rec: jobs.JobRecord,
    exec_host: hosts.ExecutionHost,
    plan: templates.TemplatePlan,
) -> tuple[dict[str, Any] | None, dict[str, Any], dict[str, dict[str, Any]]]:
  """Validates exit code, logs, and required outputs; returns `(err, payload, by_name)`."""
  timed_out = rec.status not in jobs.TERMINAL_STATUSES
  payload = app.job_store.get_job_result_payload(rec.job_id)
  artifacts: list[dict[str, Any]] = list(payload.get("artifacts") or [])
  by_name: dict[str, dict[str, Any]] = {}
  present_sizes: dict[str, int] = {}
  for art in artifacts:
    name = str(art.get("name") or "")
    rel = str(art.get("rel_path") or name)
    sz = int(art.get("size_bytes") or 0)
    if name:
      by_name[name] = art
      present_sizes[name] = sz
    if rel:
      present_sizes[rel] = sz

  extra_logs: list[str] = []
  for log_cand in ("logFile.txt", "proj.log"):
    if log_cand in by_name:
      try:
        extra_logs.append(
            exec_host.read_text(
                str(by_name[log_cand]["path"]), max_bytes=131072
            )
        )
      except hosts.HostError:
        pass

  ok_run, err_code, err_msg = typed_parsers.diagnose_typed_solver_run(
      returncode=payload.get("returncode"),
      stdout_text=str(payload.get("stdout_tail") or ""),
      stderr_text=str(payload.get("stderr_tail") or ""),
      extra_log_text="\n".join(extra_logs),
      cli_family=rec.cli_family,
      timed_out=timed_out,
      present_files=present_sizes,
      required_any_outputs=plan.expected_outputs,
      status=str(payload.get("status") or rec.status),
  )
  if not ok_run:
    return (
        _typed_err(
            err_code,
            err_msg,
            job_id=rec.job_id,
            result={
                "status": rec.status,
                "returncode": rec.returncode,
                "stdout_tail": payload.get("stdout_tail", ""),
                "stderr_tail": payload.get("stderr_tail", ""),
            },
            files=[str(a.get("path") or a.get("name")) for a in artifacts],
            warnings=plan.warnings,
            dry_run=False,
        ),
        payload,
        by_name,
    )
  return None, payload, by_name


def _find_dataset_artifact(
    by_name: Mapping[str, dict[str, Any]],
    preferred_names: Sequence[str],
) -> dict[str, Any] | None:
  """Selects the primary `.ds` artifact produced in a job working directory."""
  lower_map = {k.lower(): v for k, v in by_name.items()}
  for pref in preferred_names:
    if pref.startswith("*.") or not pref.lower().endswith(".ds"):
      continue
    cand = lower_map.get(pref.lower())
    if cand and int(cand.get("size_bytes") or 0) > 0:
      return cand
  for name, art in sorted(by_name.items()):
    if name.lower().endswith(".ds") and int(art.get("size_bytes") or 0) > 0:
      return art
  return None


# ---------------------------------------------------------------------------
# Multi-RPC Bundled Vendor MCP Stdio Sequence Helper
# ---------------------------------------------------------------------------
def _decode_vendor_rpc_item(resp: Mapping[str, Any]) -> tuple[bool, str, Any]:
  """Extracts `(ok, error_code, payload)` from one JSON-RPC `tools/call` reply."""
  if "error" in resp and isinstance(resp["error"], Mapping):
    err_obj = resp["error"]
    return (
        False,
        "VENDOR_JSONRPC_ERROR",
        hosts.scrub_license_endpoints(
            str(err_obj.get("message", "Vendor JSON-RPC error"))
        ),
    )
  call_res = resp.get("result") or {}
  is_err = bool(call_res.get("isError", False))
  extracted: Any = call_res.get("structuredContent")
  if extracted is None:
    texts: list[str] = []
    for item in call_res.get("content") or []:
      if isinstance(item, Mapping) and item.get("type") == "text":
        texts.append(hosts.scrub_license_endpoints(str(item.get("text", ""))))
    joined = "\n".join(texts).strip()
    if joined:
      try:
        extracted = json.loads(joined)
      except ValueError:
        extracted = {"text": joined}
    else:
      extracted = {}
  if is_err:
    return False, "VENDOR_TOOL_REPORTED_ERROR", extracted
  return True, "OK", extracted


def _run_vendor_sequence(
    app: Any,
    server_name: str,
    calls: Sequence[tuple[str, Mapping[str, Any]]],
    *,
    allow_concurrent: bool = False,
    queue_timeout: float = 30.0,
    target: str = "auto",
    host: str = "",
    install_dir: str = "",
    timeout: float = 60.0,
) -> tuple[dict[str, Any] | None, list[tuple[str, bool, str, Any]]]:
  """Validates and executes a sequence of `tools/call` RPCs in one stdio run."""
  spec = vendor_proxy.resolve_vendor_server(server_name)
  if spec is None:
    return (
        _typed_err(
            "UNKNOWN_VENDOR_SERVER",
            f"Unknown vendor MCP server {server_name!r}.",
        ),
        [],
    )

  has_mutating = False
  validated_calls: list[tuple[str, dict[str, Any]]] = []
  for tname, raw_args in calls:
    tdef = spec.tool_map.get(tname)
    if tdef is None:
      return (
          _typed_err(
              "UNKNOWN_VENDOR_TOOL",
              f"Unknown tool {tname!r} on vendor server {spec.name!r}.",
          ),
          [],
      )
    args_dict = dict(raw_args or {})
    guard_res = script_guard.inspect_vendor_arguments(tdef.name, args_dict)
    if not guard_res.ok:
      first = guard_res.violations[0]
      return (
          _typed_err(
              "SCRIPT_GUARD_BLOCKED",
              first.message,
              error_extra={
                  "rule_id": first.rule_id,
                  "violations": [v.to_dict() for v in guard_res.violations],
              },
          ),
          [],
      )
    if not tdef.read_only:
      has_mutating = True
    validated_calls.append((tdef.name, args_dict))

  try:
    exec_host = app.router.select(target, host)
    install_root = exec_host.resolve_install_root(install_dir)
    exe_path = exec_host.resolve_vendor_mcp_exe(spec.name, install_root)
    if has_mutating:
      app.job_store.wait_for_solver_slot(
          exec_host,
          allow_concurrent=allow_concurrent,
          queue_timeout=queue_timeout,
      )
    rpc_reqs: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {
                    "name": "ads-simulation-typed",
                    "version": "1.0.0",
                },
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]
    for offset, (tname, args_dict) in enumerate(validated_calls):
      rpc_reqs.append({
          "jsonrpc": "2.0",
          "id": 2 + offset,
          "method": "tools/call",
          "params": {"name": tname, "arguments": args_dict},
      })
    relay = exec_host.run_vendor_mcp_stdio(
        spec.name,
        exe_path,
        rpc_reqs,
        install_root=install_root,
        timeout_sec=float(timeout),
    )
  except (hosts.HostError, jobs.JobStoreError) as exc:
    return _typed_err(exc.code, exc.message), []

  responses = relay.get("responses") or {}
  step_results: list[tuple[str, bool, str, Any]] = []
  for offset, (tname, _) in enumerate(validated_calls):
    rid = str(2 + offset)
    resp = responses.get(rid)
    if not isinstance(resp, Mapping):
      return (
          _typed_err(
              "VENDOR_MCP_NO_RESPONSE",
              f"Vendor server {spec.name!r} returned no response for"
              f" {tname!r}.",
              error_extra={"stderr_tail": relay.get("stderr_tail", [])},
          ),
          step_results,
      )
    ok_step, code_step, data_step = _decode_vendor_rpc_item(resp)
    step_results.append((tname, ok_step, code_step, data_step))
  return None, step_results


def _resolve_xxpro_session_prefix(
    app: Any,
    *,
    session_id: int | None,
    target: str,
    host: str,
    install_dir: str,
    timeout: float,
) -> tuple[
    dict[str, Any] | None, list[tuple[str, dict[str, Any]]], dict[str, Any]
]:
  """Discovers or selects an XXPro session before `xxpro_*` session tools."""
  try:
    exec_host = app.router.select(target, host)
  except hosts.HostError as exc:
    return _typed_err(exc.code, exc.message), [], {}

  if exec_host.is_fake:
    prefix: list[tuple[str, dict[str, Any]]] = []
    if session_id is not None:
      prefix.append(("connect_session", {"session_id": int(session_id)}))
    return None, prefix, {"mode": "fake_session"}

  err, steps = _run_vendor_sequence(
      app,
      "keysight-xxpro-mcp",
      [("list_sessions", {})],
      target=target,
      host=host,
      install_dir=install_dir,
      timeout=min(timeout, 30.0),
  )
  if err is not None:
    return err, [], {}
  _, ok_ls, code_ls, ls_data = steps[0]
  if not ok_ls:
    return _typed_err(code_ls, str(ls_data)), [], {}

  ls_dict = ls_data if isinstance(ls_data, Mapping) else {"raw": ls_data}
  active_id = ls_dict.get("active_id")
  sessions = ls_dict.get("sessions") or []

  if session_id is not None:
    return (
        None,
        [("connect_session", {"session_id": int(session_id)})],
        dict(ls_dict),
    )
  if active_id is not None:
    return None, [], dict(ls_dict)
  if isinstance(sessions, Sequence) and sessions:
    first = sessions[0]
    sid = (
        int(first.get("id", first.get("session_id", 0)))
        if isinstance(first, Mapping)
        else 0
    )
    return (
        None,
        [("connect_session", {"session_id": sid})],
        dict(ls_dict),
    )

  return (
      _typed_err(
          "NO_ACTIVE_XXPRO_SESSION",
          "No running SIPro/PIPro/RFPro GUI session was discovered by"
          " `keysight-xxpro-mcp`. Launch SIPro/PIPro/RFPro on an ADS layout"
          " first or preview the workflow with `dry_run=True`.",
          result={"session_discovery": dict(ls_dict)},
      ),
      [],
      dict(ls_dict),
  )


# ---------------------------------------------------------------------------
# Tool Registration Entry Point (`register_typed_tools`)
# ---------------------------------------------------------------------------
def register_typed_tools(app: Any) -> list[stdlib_mcp.RegisteredTool]:
  """Registers all 12 CL-A3 typed tools onto `AdsSimulationMcpApp`."""

  # 1. `run_circuit_netlist`
  def run_circuit_netlist(
      netlist_path: str = "",
      netlist_text: str = "",
      dataset_name: str = "",
      dry_run: bool = False,
      wait: bool = True,
      timeout: float = 120.0,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Runs a guarded ADS `hpeesofsim` circuit netlist (`.ckt`) and parses `.ds`."""
    resolved_text = netlist_text
    filename = "circuit_run.ckt"
    sibling_includes: dict[str, bytes] = {}

    if not resolved_text.strip():
      if not netlist_path.strip():
        return _typed_err(
            "MISSING_NETLIST",
            "Provide either `netlist_path` or `netlist_text`.",
            dry_run=dry_run,
        )
      try:
        raw_ckt = _read_input_bytes(app, netlist_path, target=target, host=host)
        resolved_text = raw_ckt.decode("utf-8", errors="replace")
        filename = pathlib.Path(netlist_path.strip().replace("\\", "/")).name
      except (hosts.HostError, templates.TemplateError) as exc:
        return _typed_err(exc.code, exc.message, dry_run=dry_run)

      local_src = pathlib.Path(netlist_path.strip())
      if local_src.is_file():
        for raw_ln in resolved_text.splitlines():
          m = _INCLUDE_RE.match(raw_ln.split(";", 1)[0])
          if not m:
            continue
          inc_ref = (m.group(1) or m.group(2) or m.group(3) or "").strip()
          if (
              not inc_ref
              or "/" in inc_ref
              or "\\" in inc_ref
              or ".." in inc_ref
          ):
            continue
          cand_inc = local_src.parent / inc_ref
          if cand_inc.is_file():
            sibling_includes[cand_inc.name] = cand_inc.read_bytes()
    elif netlist_path.strip():
      filename = pathlib.Path(netlist_path.strip().replace("\\", "/")).name

    try:
      plan = templates.build_circuit_netlist_plan(
          netlist_text=resolved_text,
          netlist_filename=filename,
          dataset_name=dataset_name,
          sibling_includes=sibling_includes,
      )
    except templates.TemplateError as exc:
      return _typed_err(
          exc.code,
          exc.message,
          dry_run=dry_run,
          error_extra=exc.extra,
      )

    early_resp, rec, exec_host = _execute_template_plan(
        app,
        plan,
        dry_run=dry_run,
        wait=wait,
        timeout=timeout,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
    )
    if early_resp is not None:
      return early_resp
    assert rec is not None and exec_host is not None

    if not wait:
      return _typed_ok(
          job_id=rec.job_id,
          result={"job": rec.to_dict(), "status": rec.status},
          files=[],
          warnings=plan.warnings,
          dry_run=False,
      )

    err_resp, payload, by_name = _verify_completed_job(
        app, rec, exec_host, plan
    )
    if err_resp is not None:
      return err_resp

    ds_art = _find_dataset_artifact(by_name, plan.expected_outputs)
    ds_parsed: dict[str, Any] = {}
    if ds_art is not None:
      try:
        ds_bytes = exec_host.read_bytes(str(ds_art["path"]))
        ds_parsed = typed_parsers.parse_ads_dataset(
            ds_bytes, file_path=str(ds_art["path"])
        )
      except (hosts.HostError, typed_parsers.TypedParseError) as exc:
        return _typed_err(
            exc.code,
            exc.message,
            job_id=rec.job_id,
            warnings=plan.warnings,
            dry_run=False,
        )

    file_list = [
        str(a.get("path") or a.get("name"))
        for a in payload.get("artifacts") or []
    ]
    return _typed_ok(
        job_id=rec.job_id,
        result={
            "status": rec.status,
            "returncode": rec.returncode,
            "command": list(rec.command),
            "work_dir": rec.work_dir,
            "dataset_path": str(ds_art["path"]) if ds_art else None,
            "dataset": ds_parsed,
            "stdout_tail": payload.get("stdout_tail", ""),
        },
        files=file_list,
        warnings=plan.warnings,
        dry_run=False,
    )

  # 2. `run_momentum_batch`
  def run_momentum_batch(
      project_dir: str,
      mode: str = "solve_3d",
      ds_name: str = "",
      project_name: str = "proj",
      obj_mode: str = "",
      dry_run: bool = False,
      wait: bool = True,
      timeout: float = 300.0,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Runs Momentum 3D planar EM via `adsMomWrapper` (`mesh` or `solve_3d`)."""
    try:
      staged_proj = _collect_project_dir_files(
          app, project_dir, target=target, host=host
      )
      plan = templates.build_momentum_batch_plan(
          staged_project_files=staged_proj,
          mode=mode,
          project_name=project_name,
          ds_name=ds_name,
          obj_mode=obj_mode,
      )
    except (hosts.HostError, templates.TemplateError) as exc:
      extra = exc.extra if isinstance(exc, templates.TemplateError) else None
      return _typed_err(
          exc.code, exc.message, dry_run=dry_run, error_extra=extra
      )

    early_resp, rec, exec_host = _execute_template_plan(
        app,
        plan,
        dry_run=dry_run,
        wait=wait,
        timeout=timeout,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
    )
    if early_resp is not None:
      return early_resp
    assert rec is not None and exec_host is not None

    if not wait:
      return _typed_ok(
          job_id=rec.job_id,
          result={"job": rec.to_dict(), "status": rec.status},
          files=[],
          warnings=plan.warnings,
          dry_run=False,
      )

    err_resp, payload, by_name = _verify_completed_job(
        app, rec, exec_host, plan
    )
    if err_resp is not None:
      return err_resp

    proj_tok = str(plan.metadata["project_name"])
    stm_txt = ""
    sta_txt = ""
    if f"{proj_tok}.stm" in by_name:
      try:
        stm_txt = exec_host.read_text(str(by_name[f"{proj_tok}.stm"]["path"]))
      except hosts.HostError:
        pass
    if f"{proj_tok}.sta" in by_name:
      try:
        sta_txt = exec_host.read_text(str(by_name[f"{proj_tok}.sta"]["path"]))
      except hosts.HostError:
        pass
    mom_stats = typed_parsers.parse_momentum_stats(
        stm_text=stm_txt, sta_text=sta_txt
    )

    afs_parsed: dict[str, Any] | None = None
    for afs_cand in (f"{proj_tok}.afs", f"{proj_tok}.cti"):
      if (
          afs_cand in by_name
          and int(by_name[afs_cand].get("size_bytes") or 0) > 0
      ):
        try:
          afs_bytes = exec_host.read_bytes(str(by_name[afs_cand]["path"]))
          afs_parsed = typed_parsers.parse_citifile_afs(
              afs_bytes, file_path=str(by_name[afs_cand]["path"])
          )
          break
        except (hosts.HostError, typed_parsers.TypedParseError):
          pass

    ds_art = _find_dataset_artifact(by_name, plan.expected_outputs)
    ds_parsed: dict[str, Any] | None = None
    if ds_art is not None:
      try:
        ds_bytes = exec_host.read_bytes(str(ds_art["path"]))
        ds_parsed = typed_parsers.parse_ads_dataset(
            ds_bytes, file_path=str(ds_art["path"])
        )
      except (hosts.HostError, typed_parsers.TypedParseError):
        pass

    file_list = [
        str(a.get("path") or a.get("name"))
        for a in payload.get("artifacts") or []
    ]
    return _typed_ok(
        job_id=rec.job_id,
        result={
            "mode": plan.metadata["mode"],
            "status": rec.status,
            "returncode": rec.returncode,
            "command": list(rec.command),
            "work_dir": rec.work_dir,
            "statistics": mom_stats,
            "afs": afs_parsed,
            "dataset": ds_parsed,
            "stdout_tail": payload.get("stdout_tail", ""),
        },
        files=file_list,
        warnings=plan.warnings,
        dry_run=False,
    )

  # 3. `parse_dataset`
  def parse_dataset(
      path: str,
      kind: str = "auto",
      target: str = "auto",
      host: str = "",
  ) -> dict[str, Any]:
    """Parses an ADS dataset (`.ds`) or Momentum CITIfile (`.afs` / `.cti`)."""
    try:
      raw_bytes = _read_input_bytes(app, path, target=target, host=host)
    except (hosts.HostError, templates.TemplateError) as exc:
      return _typed_err(exc.code, exc.message)

    norm_kind = (kind or "auto").strip().lower()
    ext = pathlib.Path(path.strip()).suffix.lower()
    is_citi = norm_kind in ("afs", "cti", "citifile") or (
        norm_kind == "auto"
        and (
            ext in (".afs", ".cti", ".citi")
            or raw_bytes[:128].lstrip().upper().startswith(b"CITIFILE")
        )
    )

    try:
      if is_citi:
        parsed = typed_parsers.parse_citifile_afs(raw_bytes, file_path=path)
      else:
        parsed = typed_parsers.parse_ads_dataset(raw_bytes, file_path=path)
    except (typed_parsers.TypedParseError, ValueError) as exc:
      code = (
          exc.code
          if isinstance(exc, typed_parsers.TypedParseError)
          else "PARSE_ERROR"
      )
      return _typed_err(code, str(exc))

    warns: list[str] = []
    if parsed.get("passivity_ok") is False:
      warns.append(
          "Dataset exceeds unit passivity (max_singular_value="
          f"{parsed.get('max_singular_value')})."
      )
    return _typed_ok(
        job_id="",
        result=parsed,
        files=[path],
        warnings=warns,
    )

  # 4. `touchstone_audit`
  def touchstone_audit(
      path: str,
      nyquist_ghz: float = 0.0,
      passivity_tol: float = 1e-4,
      reciprocity_tol: float = 1e-3,
      target: str = "auto",
      host: str = "",
  ) -> dict[str, Any]:
    """Audits a Touchstone `.sNp` file for passivity, reciprocity, and DC/BW."""
    try:
      raw_bytes = _read_input_bytes(app, path, target=target, host=host)
      audit = typed_parsers.audit_touchstone_bytes(
          raw_bytes,
          file_path=path,
          nyquist_ghz=float(nyquist_ghz),
          passivity_tol=float(passivity_tol),
          reciprocity_tol=float(reciprocity_tol),
      )
    except (
        hosts.HostError,
        templates.TemplateError,
        typed_parsers.TypedParseError,
        ValueError,
    ) as exc:
      code = getattr(exc, "code", "PARSE_ERROR")
      return _typed_err(str(code), str(exc))

    return _typed_ok(
        job_id="",
        result=audit,
        files=[path],
        warnings=list(audit.get("audit_warnings") or []),
    )

  # 5. `linecalc_compute`
  def linecalc_compute(
      mode: str = "analyze",
      line_type: str = "MLIN",
      er: float = 4.4,
      h_mm: float = 1.6,
      w_mm: float = 3.0,
      l_mm: float = 25.0,
      z0_ohm: float = 50.0,
      e_eff_deg: float = 90.0,
      freq_ghz: float = 5.0,
      t_mm: float = 0.035,
      cond_s_per_m: float = 5.8e7,
      tand: float = 0.0,
      rough_mm: float = 0.0,
      g_mm: float = 0.2,
      b_mm: float = 3.2,
      dry_run: bool = False,
      timeout: float = 90.0,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Analyzes or synthesizes transmission lines (`MLIN`/`SLIN`/`CPW`) + `hpeesofsim`."""
    try:
      plan = templates.build_linecalc_plan(
          mode=mode,
          line_type=line_type,
          er=er,
          h_mm=h_mm,
          w_mm=w_mm,
          l_mm=l_mm,
          z0_ohm=z0_ohm,
          e_eff_deg=e_eff_deg,
          freq_ghz=freq_ghz,
          t_mm=t_mm,
          cond_s_per_m=cond_s_per_m,
          tand=tand,
          rough_mm=rough_mm,
          g_mm=g_mm,
          b_mm=b_mm,
      )
    except templates.TemplateError as exc:
      return _typed_err(
          exc.code, exc.message, dry_run=dry_run, error_extra=exc.extra
      )

    early_resp, rec, exec_host = _execute_template_plan(
        app,
        plan,
        dry_run=dry_run,
        wait=True,
        timeout=timeout,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
    )
    if early_resp is not None:
      return early_resp
    assert rec is not None and exec_host is not None

    err_resp, payload, by_name = _verify_completed_job(
        app, rec, exec_host, plan
    )
    if err_resp is not None:
      return err_resp

    analytical = dict(plan.metadata["analytical"])
    ds_art = _find_dataset_artifact(by_name, plan.expected_outputs)
    ds_parsed: dict[str, Any] = {}
    solver_metrics: dict[str, float] = {}
    if ds_art is not None:
      try:
        ds_bytes = exec_host.read_bytes(str(ds_art["path"]))
        ds_parsed = typed_parsers.parse_ads_dataset(
            ds_bytes, file_path=str(ds_art["path"])
        )
        if (
            ds_parsed.get("format") == "eesof_binary"
            and analytical.get("line_type") != "MCLIN"
        ):
          freqs, sp_map, z_ref = (
              typed_parsers.extract_sparam_from_dataset_bytes(ds_bytes)
          )
          solver_metrics = typed_parsers.extract_two_port_tline_metrics(
              freqs,
              sp_map.get((1, 1), ()),
              sp_map.get((2, 1), ()),
              target_freq_hz=float(analytical["freq_ghz"]) * 1e9,
              length_m=float(analytical["l_mm"]) * 1e-3,
              z_ref=z_ref,
          )
      except (hosts.HostError, typed_parsers.TypedParseError):
        pass

    merged_metrics = dict(analytical)
    if solver_metrics:
      for k in ("z0_ohm", "e_eff", "e_eff_deg", "loss_db", "delay_ps"):
        if k in solver_metrics:
          merged_metrics[k] = solver_metrics[k]

    file_list = [
        str(a.get("path") or a.get("name"))
        for a in payload.get("artifacts") or []
    ]
    return _typed_ok(
        job_id=rec.job_id,
        result={
            **merged_metrics,
            "analytical": analytical,
            "solver_extracted": solver_metrics or None,
            "dataset": ds_parsed,
            "work_dir": rec.work_dir,
        },
        files=file_list,
        warnings=plan.warnings,
        dry_run=False,
    )

  # 6. `spice_model_generate`
  def spice_model_generate(
      touchstone_path: str,
      output_subckt: str = "broadband_model.ckt",
      subckt_name: str = "",
      dry_run: bool = False,
      timeout: float = 120.0,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
  ) -> dict[str, Any]:
    """Generates a passive broadband `.ckt` macromodel from Touchstone & verifies it."""
    try:
      ts_bytes = _read_input_bytes(
          app, touchstone_path, target=target, host=host
      )
      plan = templates.build_spice_model_plan(
          touchstone_bytes=ts_bytes,
          touchstone_filename=touchstone_path,
          output_subckt=output_subckt,
          subckt_name=subckt_name,
      )
    except (
        hosts.HostError,
        templates.TemplateError,
        typed_parsers.TypedParseError,
        ValueError,
    ) as exc:
      code = getattr(exc, "code", "PARSE_ERROR")
      extra = exc.extra if isinstance(exc, templates.TemplateError) else None
      return _typed_err(str(code), str(exc), dry_run=dry_run, error_extra=extra)

    early_resp, rec, exec_host = _execute_template_plan(
        app,
        plan,
        dry_run=dry_run,
        wait=True,
        timeout=timeout,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
    )
    if early_resp is not None:
      return early_resp
    assert rec is not None and exec_host is not None

    err_resp, payload, by_name = _verify_completed_job(
        app, rec, exec_host, plan
    )
    if err_resp is not None:
      return err_resp

    out_basename = str(plan.metadata["output_subckt"])
    subckt_art = by_name.get(out_basename)
    subckt_workdir_path = (
        str(subckt_art["path"])
        if subckt_art
        else exec_host.join_path(rec.work_dir, out_basename)
    )

    # Copy to explicit absolute destination only if it resolves strictly inside
    # the job's own work_dir (prevents symlink/relative escapes and arbitrary
    # writes outside rec.work_dir).
    raw_out = output_subckt.strip()
    if raw_out and pathlib.Path(raw_out).is_absolute():
      work_dir_resolved = pathlib.Path(rec.work_dir).resolve()
      out_p = pathlib.Path(raw_out).resolve()
      if (
          out_p == work_dir_resolved
          or not out_p.is_relative_to(work_dir_resolved)
          or not script_guard.is_strictly_within_workdir(
              str(out_p), str(work_dir_resolved)
          )
      ):
        return _typed_err(
            "INVALID_OUTPUT_PATH",
            f"output_subckt {raw_out!r} resolves outside job work_dir"
            f" {rec.work_dir!r}.",
            job_id=rec.job_id,
        )
      out_p.parent.mkdir(parents=True, exist_ok=True)
      out_p.write_text(str(plan.metadata["subckt_text"]), encoding="utf-8")
      subckt_workdir_path = str(out_p)

    ds_art = _find_dataset_artifact(by_name, plan.expected_outputs)
    ds_parsed: dict[str, Any] = {}
    if ds_art is not None:
      try:
        ds_bytes = exec_host.read_bytes(str(ds_art["path"]))
        ds_parsed = typed_parsers.parse_ads_dataset(
            ds_bytes, file_path=str(ds_art["path"])
        )
      except (hosts.HostError, typed_parsers.TypedParseError):
        pass

    file_list = [
        str(a.get("path") or a.get("name"))
        for a in payload.get("artifacts") or []
    ]
    return _typed_ok(
        job_id=rec.job_id,
        result={
            "subckt_name": plan.metadata["subckt_name"],
            "output_subckt": out_basename,
            "subckt_path": subckt_workdir_path,
            "branch_element_count": plan.metadata["branch_element_count"],
            "passivity_enforced": True,
            "passivity_clamped": plan.metadata["passivity_clamped"],
            "touchstone_audit": plan.metadata["touchstone_audit"],
            "verification_dataset": ds_parsed,
            "work_dir": rec.work_dir,
        },
        files=file_list,
        warnings=plan.warnings,
        dry_run=False,
    )

  # 7. `ads_search_docs`
  def ads_search_docs(
      query: str = "",
      path: str = "",
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 30.0,
  ) -> dict[str, Any]:
    """Searches or retrieves offline Keysight ADS Python documentation via `ads-mcp`."""
    q_clean = (query or "").strip()
    p_clean = (path or "").strip()
    if not q_clean and not p_clean:
      return _typed_err(
          "MISSING_QUERY_OR_PATH",
          "Provide either `query` (for `search_docs`) or `path` (for"
          " `get_docs`).",
      )

    if p_clean:
      # `ads-mcp` `get_docs` requires stripping leading `docs:` prefix.
      norm_doc_path = p_clean.removeprefix("docs:")
      vendor_tool = "get_docs"
      vendor_args: dict[str, Any] = {"path": norm_doc_path}
    else:
      vendor_tool = "search_docs"
      vendor_args = {"query": q_clean}

    err, steps = _run_vendor_sequence(
        app,
        "ads-mcp",
        [(vendor_tool, vendor_args)],
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )
    if err is not None:
      return err
    _, ok_s, code_s, data_s = steps[0]
    if not ok_s:
      return _typed_err(code_s, str(data_s))
    return _typed_ok(
        job_id="",
        result={
            "server": "ads-mcp",
            "tool": vendor_tool,
            "query": q_clean or None,
            "path": p_clean or None,
            "data": data_s,
        },
    )

  # 8. `ads_workspace_summary`
  def ads_workspace_summary(
      action: str = "workspace_summary",
      session_id: int | None = None,
      start_local_if_needed: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 60.0,
  ) -> dict[str, Any]:
    """Lists ADS Design Environment sessions or summarizes the active workspace."""
    act = (action or "workspace_summary").strip().lower()
    if act not in ("list_sessions", "workspace_summary"):
      return _typed_err(
          "INVALID_ACTION",
          f"Unsupported `action={action!r}`; expected 'list_sessions' or"
          " 'workspace_summary'.",
      )

    err, ls_steps = _run_vendor_sequence(
        app,
        "ads-mcp",
        [("list_sessions", {})],
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=min(timeout, 30.0),
    )
    if err is not None:
      return err
    _, ok_ls, code_ls, ls_data = ls_steps[0]
    if not ok_ls:
      return _typed_err(code_ls, str(ls_data))

    if act == "list_sessions":
      return _typed_ok(
          job_id="",
          result={
              "action": "list_sessions",
              "sessions_info": ls_data,
          },
      )

    ls_map = ls_data if isinstance(ls_data, Mapping) else {}
    sessions = ls_map.get("sessions") if isinstance(ls_map, Mapping) else []
    active = ls_map.get("active") if isinstance(ls_map, Mapping) else None

    seq_calls: list[tuple[str, dict[str, Any]]] = []
    if session_id is not None:
      seq_calls.append(("connect_session", {"session_id": int(session_id)}))
    elif active is None and isinstance(sessions, Sequence) and sessions:
      first = sessions[0]
      if isinstance(first, Mapping) and "id" in first:
        seq_calls.append(("connect_session", {"session_id": int(first["id"])}))
    elif active is None and start_local_if_needed:
      seq_calls.append(("start_local_session", {}))

    seq_calls.append(("workspace_summary", {}))
    err_ws, ws_steps = _run_vendor_sequence(
        app,
        "ads-mcp",
        seq_calls,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=max(timeout, 45.0) if start_local_if_needed else timeout,
    )
    if err_ws is not None:
      return err_ws

    warns: list[str] = []
    _, ok_last, code_last, summary_data = ws_steps[-1]
    err_field = (
        str(summary_data.get("error", ""))
        if isinstance(summary_data, Mapping)
        else ""
    )
    msg_low = f"{summary_data} {err_field}".lower()
    has_err_payload = not ok_last or (
        isinstance(summary_data, Mapping) and bool(summary_data.get("error"))
    )
    if has_err_payload:
      if start_local_if_needed and (
          "no workspace" in msg_low
          or "not open" in msg_low
          or "open a workspace" in msg_low
      ):
        warns.append(
            "Local headless ADS session started cleanly; no workspace is"
            " currently open."
        )
        summary_data = {
            "mode": "local",
            "open_workspace": None,
            "libraries": [],
            "cells": [],
        }
      elif not ok_last:
        return _typed_err(code_last, str(summary_data))

    return _typed_ok(
        job_id="",
        result={
            "action": "workspace_summary",
            "local_session_started": any(
                t == "start_local_session" and ok_t
                for t, ok_t, _, _ in ws_steps
            ),
            "sessions_info": ls_data,
            "summary": summary_data,
        },
        warnings=warns,
    )

  # 9. `ads_execute_python`
  def ads_execute_python(
      code: str,
      session_id: int | None = None,
      start_local_if_needed: bool = True,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 60.0,
  ) -> dict[str, Any]:
    """Executes `script_guard`-verified Python code via `ads-mcp`."""
    guard_res = script_guard.inspect_script(code, language="python")
    if not guard_res.ok:
      first = guard_res.violations[0]
      return _typed_err(
          "SCRIPT_GUARD_BLOCKED",
          first.message,
          dry_run=dry_run,
          error_extra={
              "rule_id": first.rule_id,
              "guard": guard_res.to_dict(),
          },
      )

    if dry_run:
      return _dry_run_vendor_preview(
          app,
          result={
              "server": "ads-mcp",
              "tool": "execute_python",
              "size_bytes": guard_res.size_bytes,
              "guard": guard_res.to_dict(),
          },
          target=target,
          host=host,
          install_dir=install_dir,
      )

    try:
      exec_host = app.router.select(target, host)
    except hosts.HostError as exc:
      return _typed_err(exc.code, exc.message, dry_run=False)

    seq_calls: list[tuple[str, dict[str, Any]]] = []
    if session_id is not None:
      seq_calls.append(("connect_session", {"session_id": int(session_id)}))
    elif not exec_host.is_fake and start_local_if_needed:
      err_ls, ls_steps = _run_vendor_sequence(
          app,
          "ads-mcp",
          [("list_sessions", {})],
          target=target,
          host=host,
          install_dir=install_dir,
          timeout=min(timeout, 25.0),
      )
      if err_ls is not None:
        return err_ls
      _, ok_ls, _, ls_data = ls_steps[0]
      ls_map = ls_data if (ok_ls and isinstance(ls_data, Mapping)) else {}
      sessions = ls_map.get("sessions") or []
      if ls_map.get("active") is None:
        if (
            isinstance(sessions, Sequence)
            and sessions
            and isinstance(sessions[0], Mapping)
            and "id" in sessions[0]
        ):
          seq_calls.append(
              ("connect_session", {"session_id": int(sessions[0]["id"])})
          )
        else:
          seq_calls.append(("start_local_session", {}))

    seq_calls.append(("execute_python", {"code": code}))
    err_ex, ex_steps = _run_vendor_sequence(
        app,
        "ads-mcp",
        seq_calls,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=max(timeout, 60.0) if len(seq_calls) > 1 else timeout,
    )
    if err_ex is not None:
      return err_ex

    _, ok_py, code_py, py_data = ex_steps[-1]
    if not ok_py:
      return _typed_err(code_py, str(py_data), dry_run=False)
    if isinstance(py_data, Mapping) and py_data.get("success") is False:
      return _typed_err(
          "PYTHON_EXECUTION_ERROR",
          str(py_data.get("error") or py_data.get("stderr") or py_data),
          result=dict(py_data),
          dry_run=False,
      )

    return _typed_ok(
        job_id="",
        result={
            "server": "ads-mcp",
            "tool": "execute_python",
            "execution": py_data,
            "guard": guard_res.to_dict(),
        },
        dry_run=False,
    )

  # 10. `xxpro_inspect_project`
  def xxpro_inspect_project(
      action: str = "project_info",
      limit: int = 200,
      offset: int = 0,
      pattern: str = "",
      geometry_index: int = 0,
      session_id: int | None = None,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 30.0,
  ) -> dict[str, Any]:
    """Inspects an XXPro (SIPro/PIPro/RFPro) project, nets, instances, or analyses."""
    act = (action or "project_info").strip().lower()
    if act == "list_sessions":
      err, steps = _run_vendor_sequence(
          app,
          "keysight-xxpro-mcp",
          [("list_sessions", {})],
          target=target,
          host=host,
          install_dir=install_dir,
          timeout=timeout,
      )
      if err is not None:
        return err
      _, ok_s, code_s, data_s = steps[0]
      if not ok_s:
        return _typed_err(code_s, str(data_s))
      return _typed_ok(
          job_id="",
          result={"action": "list_sessions", "data": data_s},
      )

    if act == "project_info":
      tool_name = "xxpro_get_project_info"
      tool_args: dict[str, Any] = {}
    elif act == "list_nets":
      if int(limit) <= 0 or int(offset) < 0:
        return _typed_err(
            "INVALID_PAGINATION", "`limit` must be >= 1 and `offset` >= 0."
        )
      tool_name = "xxpro_list_nets"
      tool_args = {
          "geometry_index": str(int(geometry_index)),
          "offset": str(int(offset)),
          "limit": str(int(limit)),
      }
      if pattern.strip():
        tool_args["pattern"] = pattern.strip()
    elif act == "list_instances":
      tool_name = "xxpro_list_instances"
      tool_args = {"geometry_index": str(int(geometry_index))}
      if pattern.strip():
        tool_args["pattern"] = pattern.strip()
    elif act == "list_analyses":
      tool_name = "xxpro_list_analyses"
      tool_args = {}
    else:
      return _typed_err(
          "INVALID_ACTION",
          f"Unsupported `action={action!r}`; expected 'project_info',"
          " 'list_nets', 'list_instances', 'list_analyses', or"
          " 'list_sessions'.",
      )

    sess_err, prefix_calls, sess_meta = _resolve_xxpro_session_prefix(
        app,
        session_id=session_id,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )
    if sess_err is not None:
      return sess_err

    err, steps = _run_vendor_sequence(
        app,
        "keysight-xxpro-mcp",
        [*prefix_calls, (tool_name, tool_args)],
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )
    if err is not None:
      return err
    _, ok_last, code_last, last_data = steps[-1]
    if not ok_last:
      return _typed_err(code_last, str(last_data))

    return _typed_ok(
        job_id="",
        result={
            "server": "keysight-xxpro-mcp",
            "action": act,
            "tool": tool_name,
            "session": sess_meta,
            "data": last_data,
        },
    )

  # 11. `xxpro_configure_analysis`
  def xxpro_configure_analysis(
      analysis_name: str,
      analysis_type: str = "sipro",
      nets: list[str] | None = None,
      ref_net: str = "GND",
      auto_ports: bool = True,
      settings: dict[str, Any] | None = None,
      session_id: int | None = None,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 60.0,
  ) -> dict[str, Any]:
    """Creates and configures an SIPro/PIPro/RFPro analysis via `keysight-xxpro-mcp`."""
    try:
      safe_name = templates.require_safe_token(analysis_name, "analysis_name")
      safe_ref = (
          templates.require_safe_token(ref_net, "ref_net")
          if ref_net.strip()
          else ""
      )
      safe_nets = [
          templates.require_safe_token(n, "net_name") for n in nets or ()
      ]
    except templates.TemplateError as exc:
      return _typed_err(exc.code, exc.message, dry_run=dry_run)

    mapped_type = _XXPRO_ANALYSIS_TYPE_MAP.get(analysis_type.strip().lower())
    if mapped_type is None:
      return _typed_err(
          "INVALID_ANALYSIS_TYPE",
          f"Unsupported `analysis_type={analysis_type!r}`; expected 'sipro',"
          " 'pipro', 'pipro_dc', 'rfpro', 'PASI', 'PAAC', 'PADC', or 'FEM'.",
          dry_run=dry_run,
      )

    planned_calls: list[tuple[str, dict[str, Any]]] = [(
        "xxpro_create_analysis",
        {"analysis_name": safe_name, "analysis_type": mapped_type},
    )]
    all_nets = list(safe_nets)
    if safe_ref and safe_ref not in all_nets:
      all_nets.append(safe_ref)
    if all_nets:
      planned_calls.append((
          "xxpro_add_nets_to_analysis",
          {"analysis_name": safe_name, "net_names": ",".join(all_nets)},
      ))
    if auto_ports and safe_nets:
      port_args: dict[str, Any] = {
          "analysis_name": safe_name,
          "net_names": ",".join(safe_nets),
      }
      if safe_ref:
        port_args["ref_net"] = safe_ref
      planned_calls.append(("xxpro_add_ports_to_analysis", port_args))
    if settings:
      planned_calls.append((
          "xxpro_set_analysis_settings",
          {"analysis_name": safe_name, "settings": json.dumps(settings)},
      ))

    for tname, targs in planned_calls:
      g_res = script_guard.inspect_vendor_arguments(tname, targs)
      if not g_res.ok:
        first = g_res.violations[0]
        return _typed_err(
            "SCRIPT_GUARD_BLOCKED",
            first.message,
            dry_run=dry_run,
            error_extra={"guard": g_res.to_dict()},
        )

    if dry_run:
      return _dry_run_vendor_preview(
          app,
          result={
              "server": "keysight-xxpro-mcp",
              "analysis_name": safe_name,
              "analysis_type": mapped_type,
              "nets": all_nets,
              "planned_calls": [
                  {"tool": tn, "arguments": ta} for tn, ta in planned_calls
              ],
          },
          target=target,
          host=host,
          install_dir=install_dir,
      )

    sess_err, prefix_calls, sess_meta = _resolve_xxpro_session_prefix(
        app,
        session_id=session_id,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )
    if sess_err is not None:
      sess_err["dry_run"] = False
      return sess_err

    err, steps = _run_vendor_sequence(
        app,
        "keysight-xxpro-mcp",
        [*prefix_calls, *planned_calls],
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )
    if err is not None:
      err["dry_run"] = False
      return err

    for tname, ok_s, code_s, data_s in steps:
      if not ok_s:
        return _typed_err(
            code_s,
            f"{tname} failed: {data_s}",
            dry_run=False,
        )

    return _typed_ok(
        job_id="",
        result={
            "server": "keysight-xxpro-mcp",
            "analysis_name": safe_name,
            "analysis_type": mapped_type,
            "nets": all_nets,
            "session": sess_meta,
            "steps": [{"tool": tn, "result": d} for tn, _, _, d in steps],
        },
        dry_run=False,
    )

  # 12. `xxpro_run_analysis`
  def xxpro_run_analysis(
      analysis_name: str,
      wait: bool = True,
      release_queue: bool = True,
      poll_interval_seconds: int = 2,
      session_id: int | None = None,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 300.0,
  ) -> dict[str, Any]:
    """Launches an XXPro analysis and optionally waits for status & results."""
    try:
      safe_name = templates.require_safe_token(analysis_name, "analysis_name")
    except templates.TemplateError as exc:
      return _typed_err(exc.code, exc.message, dry_run=dry_run)

    planned_calls: list[tuple[str, dict[str, Any]]] = [(
        "xxpro_run_analysis",
        {
            "analysis_name": safe_name,
            "release_queue": "True" if release_queue else "False",
        },
    )]
    if wait:
      planned_calls.extend([
          (
              "xxpro_wait_for_simulation",
              {
                  "simulation_name": safe_name,
                  "timeout_seconds": str(max(1, int(timeout))),
                  "poll_interval_seconds": str(
                      max(1, int(poll_interval_seconds))
                  ),
              },
          ),
          ("xxpro_get_simulation_status", {}),
          (
              "xxpro_get_analysis_results_summary",
              {"analysis_name": safe_name},
          ),
      ])

    for tname, targs in planned_calls:
      g_res = script_guard.inspect_vendor_arguments(tname, targs)
      if not g_res.ok:
        first = g_res.violations[0]
        return _typed_err(
            "SCRIPT_GUARD_BLOCKED",
            first.message,
            dry_run=dry_run,
            error_extra={"guard": g_res.to_dict()},
        )

    if dry_run:
      return _dry_run_vendor_preview(
          app,
          result={
              "server": "keysight-xxpro-mcp",
              "analysis_name": safe_name,
              "wait": bool(wait),
              "planned_calls": [
                  {"tool": tn, "arguments": ta} for tn, ta in planned_calls
              ],
          },
          target=target,
          host=host,
          install_dir=install_dir,
      )

    sess_err, prefix_calls, sess_meta = _resolve_xxpro_session_prefix(
        app,
        session_id=session_id,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=min(timeout, 30.0),
    )
    if sess_err is not None:
      sess_err["dry_run"] = False
      return sess_err

    err, steps = _run_vendor_sequence(
        app,
        "keysight-xxpro-mcp",
        [*prefix_calls, *planned_calls],
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )
    if err is not None:
      err["dry_run"] = False
      return err

    for tname, ok_s, code_s, data_s in steps:
      if not ok_s:
        return _typed_err(
            code_s,
            f"{tname} failed: {data_s}",
            dry_run=False,
        )

    return _typed_ok(
        job_id="",
        result={
            "server": "keysight-xxpro-mcp",
            "analysis_name": safe_name,
            "wait": bool(wait),
            "session": sess_meta,
            "steps": [{"tool": tn, "result": d} for tn, _, _, d in steps],
        },
        dry_run=False,
    )

  tool_table: list[tuple[str, Any, bool, bool]] = [
      ("run_circuit_netlist", run_circuit_netlist, False, False),
      ("run_momentum_batch", run_momentum_batch, False, False),
      ("parse_dataset", parse_dataset, True, False),
      ("touchstone_audit", touchstone_audit, True, False),
      ("linecalc_compute", linecalc_compute, False, False),
      ("spice_model_generate", spice_model_generate, False, False),
      ("ads_search_docs", ads_search_docs, True, False),
      ("ads_workspace_summary", ads_workspace_summary, False, False),
      ("ads_execute_python", ads_execute_python, False, False),
      ("xxpro_inspect_project", xxpro_inspect_project, True, False),
      ("xxpro_configure_analysis", xxpro_configure_analysis, False, False),
      ("xxpro_run_analysis", xxpro_run_analysis, False, False),
  ]

  before_len = app.extra_tool_count
  for t_name, t_fn, is_ro, is_destr in tool_table:
    app.register_extra_tool(
        t_name,
        t_fn,
        description=(t_fn.__doc__ or t_name).strip(),
        read_only=is_ro,
        destructive=is_destr,
    )
  # Return empty list because `app.register_extra_tool` already appended each
  # `RegisteredTool` to `app._extra_tools` (preventing double registration in
  # `AdsSimulationMcpApp.__init__`).
  del before_len
  return []
