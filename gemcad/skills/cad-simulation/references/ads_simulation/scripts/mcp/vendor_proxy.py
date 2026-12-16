"""Guarded stdio JSON-RPC 2.0 relay for bundled Keysight ADS vendor MCP servers.

Bridges `ads-simulation` to the three vendor MCP binaries shipped inside
Keysight ADS installations:
  1. `ads-mcp` (`bin\\ads-mcp.exe`): 8 tools (offline `search_docs`/`get_docs`,
     session lifecycle, `workspace_summary`, `execute_python`).
  2. `keysight-xxpro-mcp` (`fem\\*\\mcp\\keysight-xxpro-mcp.exe`): 4 stdio
     bootstrap tools + 32 SIPro/PIPro/RFPro/PEPro/QuantumPro session-worker
     tools (36 total).
  3. `keysight-tcd-mcp` (`tcd\\*\\mcp\\keysight-tcd-mcp.exe`): 4 stdio
     bootstrap tools + 2 electro-thermal session-worker tools (6 total).

Every call validates the server name and tool name against the verified vendor
tool catalog and runs `script_guard.inspect_vendor_arguments` BEFORE spawning or
forwarding to the vendor binary.
"""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
import json
from typing import Any

if __package__:
  from . import hosts
  from . import jobs
  from . import script_guard
else:
  import hosts  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import jobs  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import script_guard  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top


@dataclasses.dataclass(frozen=True)
class VendorToolDef:
  """Metadata for one verified tool on a Keysight vendor MCP server."""

  name: str
  tier: str  # 'bootstrap' or 'session_worker'
  read_only: bool
  description: str


@dataclasses.dataclass(frozen=True)
class VendorServerSpec:
  """Catalog entry for one bundled Keysight vendor MCP server."""

  name: str
  aliases: tuple[str, ...]
  windows_rel_hint: str
  linux_rel_hint: str
  description: str
  tools: tuple[VendorToolDef, ...]

  @property
  def tool_map(self) -> dict[str, VendorToolDef]:
    return {t.name: t for t in self.tools}


_ADS_MCP_TOOLS: tuple[VendorToolDef, ...] = (
    VendorToolDef(
        "connect_session",
        "bootstrap",
        False,
        "Attach to a running ADS Design Environment RPyC session.",
    ),
    VendorToolDef(
        "disconnect_session",
        "bootstrap",
        False,
        "Disconnect from the currently attached ADS session.",
    ),
    VendorToolDef(
        "execute_python",
        "bootstrap",
        False,
        "Execute guarded Python code inside the active ADS DE session.",
    ),
    VendorToolDef(
        "get_docs",
        "bootstrap",
        True,
        "Retrieve full offline ADS documentation page content by doc ID/path.",
    ),
    VendorToolDef(
        "list_sessions",
        "bootstrap",
        True,
        "List discoverable ADS Design Environment sessions on the host.",
    ),
    VendorToolDef(
        "search_docs",
        "bootstrap",
        True,
        "Search bundled offline Keysight ADS documentation.",
    ),
    VendorToolDef(
        "start_local_session",
        "bootstrap",
        False,
        "Start a local headless in-process ADS Design Environment session.",
    ),
    VendorToolDef(
        "workspace_summary",
        "bootstrap",
        True,
        "Summarize open libraries, cells, and views in the active ADS session.",
    ),
)

_XXPRO_BOOTSTRAP_TOOLS: tuple[VendorToolDef, ...] = (
    VendorToolDef(
        "connect_session",
        "bootstrap",
        False,
        "Connect `keysight-xxpro-mcp` to a running SIPro/PIPro/RFPro session.",
    ),
    VendorToolDef(
        "get_skill",
        "bootstrap",
        True,
        "Retrieve bundled XXPro automation skill instructions by skill name.",
    ),
    VendorToolDef(
        "list_sessions",
        "bootstrap",
        True,
        "List active EMPro / XXPro (SIPro, PIPro, RFPro) sessions.",
    ),
    VendorToolDef(
        "list_skills",
        "bootstrap",
        True,
        "List bundled XXPro automation skills available offline.",
    ),
)

_XXPRO_SESSION_TOOL_NAMES: tuple[tuple[str, bool, str], ...] = (
    ("query_api_docs", True, "Search EMPro / XXPro Python API documentation."),
    (
        "execute_python",
        False,
        "Execute guarded Python inside active XXPro session.",
    ),
    ("xxpro_get_project_info", True, "Inspect active XXPro project metadata."),
    ("xxpro_list_instances", True, "List component instances in XXPro layout."),
    ("xxpro_list_nets", True, "List nets and net classifications in XXPro."),
    (
        "xxpro_get_nets_between_instances",
        True,
        "Find nets connecting two component instances.",
    ),
    ("xxpro_get_net_pins", True, "List pins belonging to a specified net."),
    (
        "xxpro_set_net_type",
        False,
        "Set power/ground/signal classification on a net.",
    ),
    (
        "xxpro_list_analyses",
        True,
        "List SIPro/PIPro/RFPro analyses in project.",
    ),
    (
        "xxpro_create_analysis",
        False,
        "Create a new SIPro/PIPro/RFPro analysis.",
    ),
    ("xxpro_clone_analysis", False, "Clone an existing XXPro analysis setup."),
    ("xxpro_rename_analysis", False, "Rename an XXPro analysis."),
    ("xxpro_delete_analysis", False, "Delete an XXPro analysis from project."),
    (
        "xxpro_get_analysis_summary",
        True,
        "Summarize setup of an XXPro analysis.",
    ),
    (
        "xxpro_list_analysis_nets",
        True,
        "List nets assigned to an XXPro analysis.",
    ),
    ("xxpro_add_nets_to_analysis", False, "Add nets to an XXPro analysis."),
    (
        "xxpro_remove_nets_from_analysis",
        False,
        "Remove nets from an XXPro analysis.",
    ),
    ("xxpro_add_ports_to_analysis", False, "Add ports/VRMs/sinks to analysis."),
    (
        "xxpro_remove_ports_from_analysis",
        False,
        "Remove ports from an XXPro analysis.",
    ),
    (
        "xxpro_get_analysis_settings",
        True,
        "Read frequency sweep and solver options for an XXPro analysis.",
    ),
    (
        "xxpro_set_analysis_settings",
        False,
        "Update frequency plan or mesh settings on an XXPro analysis.",
    ),
    ("xxpro_run_analysis", False, "Launch an XXPro EM extraction analysis."),
    (
        "xxpro_get_simulation_status",
        True,
        "Poll running XXPro simulation status.",
    ),
    (
        "xxpro_wait_for_simulation",
        True,
        "Wait for an XXPro simulation to finish.",
    ),
    (
        "xxpro_get_analysis_results_summary",
        True,
        "Summarize completed XXPro simulation results.",
    ),
    (
        "xxpro_view_s_parameters",
        True,
        "Inspect extracted S-parameter metrics from an XXPro analysis.",
    ),
    ("xxpro_get_skew", True, "Compute differential or bus propagation skew."),
    (
        "xxpro_parametrize_net",
        False,
        "Create sweepable geometry parameters on a net.",
    ),
    (
        "xxpro_unparametrize_net",
        False,
        "Remove geometry parametrization from a net.",
    ),
    ("xxpro_get_net_parameters", True, "List active parameters on a net."),
    (
        "xxpro_set_net_parameter",
        False,
        "Set parameter value on a parametrized net.",
    ),
    ("xxpro_set_via_backdrill", False, "Configure via backdrill depth/layer."),
)

_TCD_TOOLS: tuple[VendorToolDef, ...] = (
    VendorToolDef(
        "connect_session",
        "bootstrap",
        False,
        "Connect `keysight-tcd-mcp` to a running TCD electro-thermal session.",
    ),
    VendorToolDef(
        "get_skill",
        "bootstrap",
        True,
        "Retrieve bundled TCD automation skill documentation.",
    ),
    VendorToolDef(
        "list_sessions",
        "bootstrap",
        True,
        "List discoverable Keysight TCD sessions.",
    ),
    VendorToolDef(
        "list_skills",
        "bootstrap",
        True,
        "List bundled Keysight TCD automation skills.",
    ),
    VendorToolDef(
        "query_api_docs",
        "session_worker",
        True,
        "Query Keysight TCD Python API documentation in an active session.",
    ),
    VendorToolDef(
        "execute_python",
        "session_worker",
        False,
        "Execute guarded Python code inside an active TCD session.",
    ),
)

VENDOR_SERVERS: dict[str, VendorServerSpec] = {
    "ads-mcp": VendorServerSpec(
        name="ads-mcp",
        aliases=("ads-mcp", "ads_mcp", "adsmcp", "bin\\ads-mcp.exe"),
        windows_rel_hint="bin\\ads-mcp.exe",
        linux_rel_hint="bin/ads-mcp",
        description=(
            "Keysight ADS Design Environment & offline documentation MCP"
            " server."
        ),
        tools=_ADS_MCP_TOOLS,
    ),
    "keysight-xxpro-mcp": VendorServerSpec(
        name="keysight-xxpro-mcp",
        aliases=(
            "keysight-xxpro-mcp",
            "keysight_xxpro_mcp",
            "xxpro-mcp",
            "xxpro_mcp",
            "xxpro",
        ),
        windows_rel_hint="fem\\*\\mcp\\keysight-xxpro-mcp.exe",
        linux_rel_hint="fem/*/mcp/keysight-xxpro-mcp",
        description=(
            "Keysight XXPro (SIPro, PIPro, RFPro, PEPro, QuantumPro) MCP"
            " server."
        ),
        tools=_XXPRO_BOOTSTRAP_TOOLS
        + tuple(
            VendorToolDef(n, "session_worker", ro, desc)
            for n, ro, desc in _XXPRO_SESSION_TOOL_NAMES
        ),
    ),
    "keysight-tcd-mcp": VendorServerSpec(
        name="keysight-tcd-mcp",
        aliases=(
            "keysight-tcd-mcp",
            "keysight_tcd_mcp",
            "tcd-mcp",
            "tcd_mcp",
            "tcd",
        ),
        windows_rel_hint="tcd\\*\\mcp\\keysight-tcd-mcp.exe",
        linux_rel_hint="tcd/*/mcp/keysight-tcd-mcp",
        description="Keysight Electro-Thermal (TCD) MCP server.",
        tools=_TCD_TOOLS,
    ),
}


def resolve_vendor_server(server: str) -> VendorServerSpec | None:
  """Resolves `server` alias to its canonical `VendorServerSpec`."""
  if not server or not server.strip():
    return None
  norm = server.strip().lower()
  for spec in VENDOR_SERVERS.values():
    if norm == spec.name or norm in {a.lower() for a in spec.aliases}:
      return spec
  return None


class VendorMcpProxy:
  """Stdio JSON-RPC 2.0 relay with static script guard for vendor MCP tools."""

  def __init__(
      self,
      router: hosts.HostRouter,
      job_store: jobs.JobStore,
  ) -> None:
    self._router = router
    self._job_store = job_store

  def list_tools(
      self,
      server: str,
      *,
      include_session_tools: bool = True,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 30.0,
  ) -> dict[str, Any]:
    """Lists bootstrap and session-worker tools for a Keysight vendor MCP."""
    spec = resolve_vendor_server(server)
    if spec is None:
      return {
          "ok": False,
          "error": {
              "code": "UNKNOWN_VENDOR_SERVER",
              "message": (
                  f"Unknown vendor MCP server {server!r}. Valid servers:"
                  f" {sorted(VENDOR_SERVERS.keys())}."
              ),
          },
      }

    try:
      exec_host = self._router.select(target, host)
      install_root = exec_host.resolve_install_root(install_dir)
      exe_path = exec_host.resolve_vendor_mcp_exe(spec.name, install_root)
      relay = exec_host.run_vendor_mcp_stdio(
          spec.name,
          exe_path,
          [
              {
                  "jsonrpc": "2.0",
                  "id": 1,
                  "method": "initialize",
                  "params": {
                      "protocolVersion": "2024-11-05",
                      "capabilities": {},
                      "clientInfo": {
                          "name": "ads-simulation-proxy",
                          "version": "1.0.0",
                      },
                  },
              },
              {"jsonrpc": "2.0", "method": "notifications/initialized"},
              {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
          ],
          install_root=install_root,
          timeout_sec=float(timeout),
      )
    except hosts.HostError as exc:
      return {"ok": False, "error": exc.to_dict()}

    live_tools_by_name: dict[str, dict[str, Any]] = {}
    resp_2 = (relay.get("responses") or {}).get("2") or {}
    raw_tools = (resp_2.get("result") or {}).get("tools") or []
    for item in raw_tools:
      if isinstance(item, Mapping) and isinstance(item.get("name"), str):
        live_tools_by_name[str(item["name"])] = dict(item)

    tools_out: list[dict[str, Any]] = []
    for tdef in spec.tools:
      if not include_session_tools and tdef.tier != "bootstrap":
        continue
      live_entry = live_tools_by_name.get(tdef.name)
      entry: dict[str, Any] = {
          "name": tdef.name,
          "tier": tdef.tier,
          "readOnly": tdef.read_only,
          "description": (
              str(live_entry.get("description") or tdef.description)
              if live_entry
              else tdef.description
          ),
      }
      if live_entry and isinstance(live_entry.get("inputSchema"), Mapping):
        entry["inputSchema"] = dict(live_entry["inputSchema"])
      tools_out.append(entry)

    bootstrap_count = sum(1 for t in spec.tools if t.tier == "bootstrap")
    session_count = sum(1 for t in spec.tools if t.tier == "session_worker")
    return {
        "ok": True,
        "server": spec.name,
        "description": spec.description,
        "exe_path": exe_path,
        "live_stdio_verified": bool(relay.get("ok")),
        "bootstrap_tool_count": bootstrap_count,
        "session_tool_count": session_count,
        "tool_count": len(tools_out),
        "tools": tools_out,
    }

  def call_tool(
      self,
      server: str,
      tool: str,
      *,
      arguments: Mapping[str, Any] | None = None,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 60.0,
  ) -> dict[str, Any]:
    """Validates and relays one `tools/call` request to a vendor MCP binary."""
    spec = resolve_vendor_server(server)
    if spec is None:
      return {
          "ok": False,
          "error": {
              "code": "UNKNOWN_VENDOR_SERVER",
              "message": (
                  f"Unknown vendor MCP server {server!r}. Valid servers:"
                  f" {sorted(VENDOR_SERVERS.keys())}."
              ),
          },
      }

    t_clean = (tool or "").strip()
    tdef = spec.tool_map.get(t_clean)
    if tdef is None:
      return {
          "ok": False,
          "server": spec.name,
          "error": {
              "code": "UNKNOWN_VENDOR_TOOL",
              "message": (
                  f"Unknown tool {tool!r} for vendor server {spec.name!r}."
                  " Call `vendor_mcp_list_tools` to inspect supported tools."
              ),
              "supported_tools": [t.name for t in spec.tools],
          },
      }

    if arguments is not None and not isinstance(arguments, Mapping):
      return {
          "ok": False,
          "server": spec.name,
          "tool": tdef.name,
          "error": {
              "code": "INVALID_ARGUMENTS",
              "message": "`arguments` must be a JSON object/dictionary.",
          },
      }
    args_dict = dict(arguments or {})

    guard_res = script_guard.inspect_vendor_arguments(tdef.name, args_dict)
    if not guard_res.ok:
      first = guard_res.violations[0]
      return {
          "ok": False,
          "server": spec.name,
          "tool": tdef.name,
          "guard": guard_res.to_dict(),
          "error": {
              "code": "SCRIPT_GUARD_BLOCKED",
              "rule_id": first.rule_id,
              "message": first.message,
              "violations": [v.to_dict() for v in guard_res.violations],
          },
      }

    try:
      ctx, exe_path = hosts.resolve_execution_context(
          self._router,
          target=target,
          host=host,
          install_dir=install_dir,
          vendor_server=spec.name,
          dry_run=dry_run,
      )
    except hosts.HostError as exc:
      return {
          "ok": False,
          "server": spec.name,
          "tool": tdef.name,
          "error": exc.to_dict(),
      }

    if dry_run:
      if not exe_path:
        rel_hint = (
            spec.linux_rel_hint
            if ctx.os_family == "linux"
            else spec.windows_rel_hint
        )
        exe_path = hosts.join_os_path(ctx.os_family, ctx.install_root, rel_hint)
      return {
          "ok": True,
          "dry_run": True,
          "server": spec.name,
          "tool": tdef.name,
          "tier": tdef.tier,
          "arguments": args_dict,
          "exe_path": exe_path,
          "host_resolved": ctx.host_resolved,
          "guard": guard_res.to_dict(),
          "warnings": [ctx.warning] if ctx.warning else [],
      }

    exec_host = ctx.exec_host
    install_root = ctx.install_root
    assert exec_host is not None

    queued_pids: list[int] = []
    if not tdef.read_only:
      try:
        queued_pids = self._job_store.wait_for_solver_slot(
            exec_host,
            allow_concurrent=allow_concurrent,
            queue_timeout=queue_timeout,
        )
      except jobs.JobStoreError as exc:
        return {
            "ok": False,
            "server": spec.name,
            "tool": tdef.name,
            "error": exc.to_dict(),
        }

    rpc_requests: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {
                    "name": "ads-simulation-proxy",
                    "version": "1.0.0",
                },
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tdef.name, "arguments": args_dict},
        },
    ]

    try:
      relay = exec_host.run_vendor_mcp_stdio(
          spec.name,
          exe_path,
          rpc_requests,
          install_root=install_root,
          timeout_sec=float(timeout),
      )
    except hosts.HostError as exc:
      return {
          "ok": False,
          "server": spec.name,
          "tool": tdef.name,
          "error": exc.to_dict(),
      }

    resp_2 = (relay.get("responses") or {}).get("2")
    if not isinstance(resp_2, Mapping):
      return {
          "ok": False,
          "server": spec.name,
          "tool": tdef.name,
          "error": {
              "code": "VENDOR_MCP_NO_RESPONSE",
              "message": (
                  f"Vendor server {spec.name!r} returned no JSON-RPC response"
                  f" for tool {tdef.name!r}."
              ),
              "stderr_tail": relay.get("stderr_tail", []),
          },
      }

    if "error" in resp_2 and isinstance(resp_2["error"], Mapping):
      err_obj = resp_2["error"]
      return {
          "ok": False,
          "server": spec.name,
          "tool": tdef.name,
          "error": {
              "code": "VENDOR_JSONRPC_ERROR",
              "rpc_code": err_obj.get("code"),
              "message": hosts.scrub_license_endpoints(
                  str(err_obj.get("message", "Vendor JSON-RPC error"))
              ),
          },
      }

    call_res = resp_2.get("result") or {}
    is_err = bool(call_res.get("isError", False))
    extracted: Any = call_res.get("structuredContent")
    if extracted is None:
      texts: list[str] = []
      for item in call_res.get("content") or []:
        if isinstance(item, Mapping) and item.get("type") == "text":
          texts.append(hosts.scrub_license_endpoints(str(item.get("text", ""))))
      joined_txt = "\n".join(texts).strip()
      if joined_txt:
        try:
          extracted = json.loads(joined_txt)
        except ValueError:
          extracted = {"text": joined_txt}
      else:
        extracted = {}

    if is_err:
      return {
          "ok": False,
          "server": spec.name,
          "tool": tdef.name,
          "error": {
              "code": "VENDOR_TOOL_REPORTED_ERROR",
              "message": str(extracted),
          },
      }

    return {
        "ok": True,
        "dry_run": False,
        "server": spec.name,
        "tool": tdef.name,
        "tier": tdef.tier,
        "exe_path": exe_path,
        "result": extracted,
        "guard": guard_res.to_dict(),
        "queued_behind_foreign_pids": queued_pids,
    }
