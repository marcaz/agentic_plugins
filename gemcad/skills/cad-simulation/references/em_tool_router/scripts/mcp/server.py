"""Lightweight `em-tool-router` MCP server (7 read-only routing & catalog tools).

Exposes:
1. `search_eda_api`: read-only search over `eda_api_catalog.json.gz` (filters:
   `vendor`, `layer`, `solver`, `verified`, `module`, `limit`, `include_stats`).
2. `get_eda_api_detail`: two-stage hydration returning full untruncated catalog
   records, card members, family/flag members, and reference file pointers for
   1..20 `row_id`, `card_id`, or `family_id` values.
3. `recommend_tool`: physics/task-to-skill routing backed by
   `references/routing_matrix.json`.
4. `list_cross_tool_pipelines`: lists the 4 cross-tool handoff pipelines in
   `references/cross_tool_pipelines.json`.
5. `get_pipeline`: returns full step-by-step handoff gates and vendor skill
   rule pointers for a pipeline ID.
6. `describe_eda_hosts`: static Linux/Windows host capability summary by default
   (`license_seats = "unknown"`); `probe=True` runs a read-only host check,
   reporting seat counts only when real `lmstat` succeeds.
7. `list_mcp_servers`: returns the 4 vendor simulation MCPs plus
   `em-tool-router` with tool counts, skill names, and setup commands.
"""

from __future__ import annotations

from collections.abc import Mapping
import importlib
from typing import Any

if __package__:
  from . import hosts_probe  # pylint: disable=g-import-not-at-top
  from . import router_data  # pylint: disable=g-import-not-at-top
  from . import stdlib_mcp  # pylint: disable=g-import-not-at-top
else:
  import hosts_probe  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import router_data  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import stdlib_mcp  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

SERVER_NAME = "em-tool-router"
SERVER_VERSION = "1.0.0"

_HOST_CAPABILITY_DESC = "local Linux/Windows host readiness"

SERVER_INSTRUCTIONS = (
    "Multi-vendor EDA router (`em-tool-router`) MCP server. Call"
    " `recommend_tool` to pick the primary vendor skill and MCP server,"
    " `list_cross_tool_pipelines` / `get_pipeline` for multi-solver handoff"
    " gates, `search_eda_api` + `get_eda_api_detail` to look up and hydrate"
    " verified API/Tcl/AEL/VBA/CLI signatures across 67,600+ catalog rows,"
    " `describe_eda_hosts` for"
    f" {_HOST_CAPABILITY_DESC}, and `list_mcp_servers` for available MCP"
    " servers and setup commands."
)


def ok_envelope(payload: Mapping[str, Any]) -> dict[str, Any]:
  """Wraps `payload` in a standard `ok: True` response envelope."""
  out: dict[str, Any] = {"ok": True}
  out.update(payload)
  return out


def err_envelope(
    code: str,
    message: str,
    *,
    suggestion: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds a structured `ok: False` error envelope with `error.code`."""
  err_obj: dict[str, Any] = {"code": code, "message": message}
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


class EmToolRouterMcpApp:
  """Container binding all 7 read-only `em-tool-router` MCP tools."""

  def __init__(
      self,
      *,
      data_service: router_data.RouterDataService | None = None,
      host_service: hosts_probe.HostDescriptorService | None = None,
      fake_host: bool | None = None,
  ) -> None:
    """Initializes the application services.

    Args:
      data_service: Optional custom `RouterDataService` instance for tests;
        `None` loads default skill reference JSONs and catalog.
      host_service: Optional custom `HostDescriptorService` instance for tests;
        `None` creates a default service respecting `fake_host`.
      fake_host: Optional boolean forcing hermetic fake-host probe mode when
        `host_service` is `None`.
    """
    self.data = data_service or router_data.RouterDataService()
    self.hosts = host_service or hosts_probe.HostDescriptorService(
        fake_mode=fake_host
    )

  def search_eda_api(
      self,
      query: str = "",
      vendor: str | None = None,
      layer: str | None = None,
      solver: str | None = None,
      verified: str | None = None,
      module: str | None = None,
      limit: int = router_data.MCP_DEFAULT_LIMIT,
      include_stats: bool = False,
  ) -> dict[str, Any]:
    """Searches the unified multi-vendor EDA API catalog (`eda_api_catalog.json.gz`).

    Empty `query` browses by filters. `limit` is 1..50 (default 8). Filters on
    fields a vendor never populates are dropped with a `warnings[]` entry;
    vendor-incompatible values return `INVALID_ARGUMENT` with valid values.
    `include_stats=True` adds `counts_by_vendor`.
    """
    try:
      result = self.data.search_eda_api(
          query=query,
          vendor=vendor,
          layer=layer,
          solver=solver,
          verified=verified,
          module=module,
          limit=limit,
          include_stats=bool(include_stats),
      )
      return ok_envelope(result)
    except router_data.LookupValidationError as exc:
      return err_envelope(exc.code, exc.message)

  def get_eda_api_detail(
      self,
      ids: list[str] | str,
      max_members: int = router_data.DETAIL_DEFAULT_MAX_MEMBERS,
  ) -> dict[str, Any]:
    """Hydrates full untruncated EDA API details for 1..20 catalog IDs.

    Accepts a single ID string or a list of 1..20 `row_id`, `card_id`, or
    `family_id` values from `search_eda_api`. Returns untruncated stored fields,
    `card_members`, up to `max_members` (`1..500`, default `200`) sibling/flag
    rows in `family_members`, `family_total_count`, `reference_files`, and
    `not_found_ids`.
    """
    try:
      result = self.data.get_eda_api_detail(ids=ids, max_members=max_members)
      return ok_envelope(result)
    except router_data.LookupValidationError as exc:
      return err_envelope(exc.code, exc.message)

  def recommend_tool(
      self,
      task: str,
      domain: str | None = None,
      vendor: str | None = None,
      os_family: str | None = None,
      input_format: str | None = None,
      limit: int = 3,
  ) -> dict[str, Any]:
    """Recommends ranked vendor skills, MCP servers, and tools for `task`."""
    try:
      result = self.data.recommend_tool(
          task=task,
          domain=domain,
          vendor=vendor,
          os_family=os_family,
          input_format=input_format,
          limit=limit,
      )
      return ok_envelope(result)
    except router_data.LookupValidationError as exc:
      return err_envelope(exc.code, exc.message)

  def list_cross_tool_pipelines(
      self,
      domain: str | None = None,
      skill: str | None = None,
  ) -> dict[str, Any]:
    """Lists the 4 canonical cross-tool simulation handoff pipelines."""
    try:
      result = self.data.list_cross_tool_pipelines(domain=domain, skill=skill)
      return ok_envelope(result)
    except router_data.LookupValidationError as exc:
      return err_envelope(exc.code, exc.message)

  def get_pipeline(self, pipeline_id: str) -> dict[str, Any]:
    """Returns full step-by-step handoff formats and gates for `pipeline_id`."""
    try:
      result = self.data.get_pipeline(pipeline_id=pipeline_id)
      return ok_envelope(result)
    except router_data.LookupValidationError as exc:
      return err_envelope(exc.code, exc.message)

  def describe_eda_hosts(
      self,
      probe: bool = False,
      host: str | None = None,
  ) -> dict[str, Any]:
    """Returns static host summary or read-only live probe (`probe=True`)."""
    try:
      result = self.hosts.describe_hosts(probe=bool(probe), host=host)
      return ok_envelope(result)
    except hosts_probe.HostProbeError as exc:
      return err_envelope(exc.code, exc.message)

  def list_mcp_servers(
      self,
      include_router: bool = True,
      skill: str | None = None,
  ) -> dict[str, Any]:
    """Lists the 4 vendor simulation MCP servers plus `em-tool-router`."""
    try:
      result = self.data.list_mcp_servers(
          include_router=bool(include_router), skill=skill
      )
      return ok_envelope(result)
    except router_data.LookupValidationError as exc:
      return err_envelope(exc.code, exc.message)


_TOOL_SPECS: tuple[tuple[str, stdlib_mcp.ToolAnnotations], ...] = (
    (
        "search_eda_api",
        stdlib_mcp.ToolAnnotations(
            title="Search Unified EDA API Catalog",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "get_eda_api_detail",
        stdlib_mcp.ToolAnnotations(
            title="Get Unified EDA API Detail",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "recommend_tool",
        stdlib_mcp.ToolAnnotations(
            title="Recommend EDA Skill & MCP Server",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "list_cross_tool_pipelines",
        stdlib_mcp.ToolAnnotations(
            title="List Cross-Tool EDA Pipelines",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "get_pipeline",
        stdlib_mcp.ToolAnnotations(
            title="Get Cross-Tool Pipeline Details",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (
        "describe_eda_hosts",
        stdlib_mcp.ToolAnnotations(
            title="Describe Linux & Windows EDA Hosts",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
    ),
    (
        "list_mcp_servers",
        stdlib_mcp.ToolAnnotations(
            title="List EDA MCP Servers",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
)


def create_stdlib_server(
    app: EmToolRouterMcpApp | None = None,
) -> stdlib_mcp.StdlibMcpServer:
  """Builds a ready-to-serve `StdlibMcpServer` with all 7 router tools."""
  mcp_app = app or EmToolRouterMcpApp()
  srv = stdlib_mcp.StdlibMcpServer(
      name=SERVER_NAME,
      version=SERVER_VERSION,
      instructions=SERVER_INSTRUCTIONS,
  )
  for method_name, annotations in _TOOL_SPECS:
    srv.add_tool(
        getattr(mcp_app, method_name),
        name=method_name,
        annotations=annotations,
    )
  return srv


def create_fastmcp_server(app: EmToolRouterMcpApp | None = None) -> Any:
  """Builds a `FastMCP` server instance when `mcp.server.fastmcp` is installed."""
  fastmcp_mod = importlib.import_module("mcp.server.fastmcp")
  fast_cls = getattr(fastmcp_mod, "FastMCP", None)
  if fast_cls is None:
    raise ImportError("mcp.server.fastmcp does not define FastMCP")
  types_mod = importlib.import_module("mcp.types")
  mcp_app = app or EmToolRouterMcpApp()
  fast = fast_cls(SERVER_NAME, instructions=SERVER_INSTRUCTIONS)
  for method_name, annotations in _TOOL_SPECS:
    mcp_ann = types_mod.ToolAnnotations(**annotations.to_dict())
    fast.add_tool(
        getattr(mcp_app, method_name),
        name=method_name,
        annotations=mcp_ann,
    )
  return fast
