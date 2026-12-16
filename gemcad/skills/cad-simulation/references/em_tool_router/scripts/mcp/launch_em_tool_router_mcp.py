#!/usr/bin/env python3
"""Dual-transport stdio launcher for the `em-tool-router` MCP server.

Invariants:
- Enforces `PYTHONDONTWRITEBYTECODE=1` and `sys.dont_write_bytecode = True`
  before importing sibling modules so plugin directories never accumulate
  `__pycache__/` directories.
- Keeps `stdout` strictly pure JSON-RPC 2.0 (`stderr` only for diagnostics).
- Uses `FastMCP` (`mcp.server.fastmcp`) when installed and falls back cleanly
  to the zero-dependency `stdlib_mcp.py` server otherwise (or with
  `--force-stdlib`).
"""

from __future__ import annotations

from collections.abc import Sequence
import dataclasses
import importlib
import os
import pathlib
import sys
from typing import Any

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True


@dataclasses.dataclass(frozen=True)
class _LauncherOptions:
  """Parsed CLI options for `launch_em_tool_router_mcp.py`."""

  transport_impl: str = "auto"
  force_stdlib: bool = False
  fake_host: bool = False


_HELP_TEXT = """\
usage: launch_em_tool_router_mcp.py [--transport-impl {auto,fastmcp,stdlib}]
                                    [--force-stdlib] [--fake-host]
"""


def sanitize_sys_path() -> None:
  """Ensures sibling modules import cleanly without shadowing `mcp` or stdlib."""
  mcp_dir = str(pathlib.Path(os.path.abspath(__file__)).parent)
  scripts_parent = str(pathlib.Path(os.path.abspath(__file__)).parents[1])
  cleaned: list[str] = []
  for entry in sys.path:
    if not entry:
      continue
    resolved = os.path.abspath(entry)
    if resolved == scripts_parent:
      continue
    cleaned.append(entry)
  if mcp_dir not in cleaned:
    cleaned.append(mcp_dir)
  sys.path[:] = cleaned


sanitize_sys_path()

if __package__:
  server_mod: Any = importlib.import_module(f"{__package__}.server")
else:
  import server as server_mod  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top


def _probe_fastmcp() -> tuple[bool, str | None]:
  """Probes whether `mcp.server.fastmcp.FastMCP` can actually be imported."""
  try:
    fastmcp_mod = importlib.import_module("mcp.server.fastmcp")
  except (ImportError, ValueError) as exc:
    exc_name = getattr(exc, "name", None) or ""
    if exc_name in ("mcp", "mcp.server") and sys.modules.get("mcp") is None:
      return False, None
    return False, str(exc)
  if getattr(fastmcp_mod, "FastMCP", None) is None:
    return False, "mcp.server.fastmcp does not define FastMCP"
  return True, None


def has_fastmcp() -> bool:
  """Returns True when `mcp.server.fastmcp.FastMCP` is importable."""
  ok, _ = _probe_fastmcp()
  return ok


def _parse_cli_options(argv: Sequence[str]) -> _LauncherOptions | None:
  """Parses launcher flags without external dependencies.

  Args:
    argv: Command-line argument tokens excluding `sys.argv[0]`.

  Returns:
    Parsed `_LauncherOptions`, or `None` when `-h` / `--help` was requested.

  Raises:
    ValueError: If an unknown flag or invalid `--transport-impl` value is given.
  """
  default_impl = (
      os.environ.get("EM_ROUTER_MCP_IMPL", "auto").strip().lower() or "auto"
  )
  transport_impl = default_impl
  force_stdlib = False
  fake_host = False
  i = 0
  n = len(argv)
  while i < n:
    tok = argv[i]
    if tok in ("-h", "--help"):
      return None
    if tok == "--force-stdlib":
      force_stdlib = True
      i += 1
      continue
    if tok == "--fake-host":
      fake_host = True
      i += 1
      continue
    if tok.startswith("--undefok"):
      if tok == "--undefok" and i + 1 < n:
        i += 2
      else:
        i += 1
      continue
    if tok == "--transport-impl":
      if i + 1 >= n:
        raise ValueError("--transport-impl requires a value.")
      transport_impl = argv[i + 1].strip().lower()
      i += 2
      continue
    if tok.startswith("--transport-impl="):
      transport_impl = tok.split("=", 1)[1].strip().lower()
      i += 1
      continue
    raise ValueError(f"Unknown argument: {tok!r}")

  if transport_impl not in ("auto", "fastmcp", "stdlib"):
    raise ValueError(
        f"Invalid --transport-impl {transport_impl!r}; choose from: auto,"
        " fastmcp, stdlib."
    )
  return _LauncherOptions(
      transport_impl=transport_impl,
      force_stdlib=force_stdlib,
      fake_host=fake_host,
  )


def main(argv: Sequence[str] | None = None) -> int:
  """Entrypoint for the `em-tool-router` stdio MCP server."""
  raw_argv = list(sys.argv[1:] if argv is None else argv)
  try:
    opts = _parse_cli_options(raw_argv)
  except ValueError as exc:
    sys.stderr.write(f"[em-tool-router-mcp] {exc}\n{_HELP_TEXT}")
    sys.stderr.flush()
    return 2

  if opts is None:
    sys.stderr.write(_HELP_TEXT)
    sys.stderr.flush()
    return 0

  if opts.fake_host:
    os.environ["EM_ROUTER_MCP_FAKE_HOST"] = "1"

  app = server_mod.EmToolRouterMcpApp(
      fake_host=True if opts.fake_host else None
  )
  impl = "stdlib" if opts.force_stdlib else opts.transport_impl

  use_fastmcp = False
  unavailable_reason: str | None = None
  if impl == "fastmcp":
    use_fastmcp, unavailable_reason = _probe_fastmcp()
  elif impl == "auto":
    use_fastmcp, unavailable_reason = _probe_fastmcp()

  if unavailable_reason:
    sys.stderr.write(
        f"[em-tool-router-mcp] FastMCP unavailable ({unavailable_reason});"
        " falling back to stdlib JSON-RPC mode.\n"
    )
    sys.stderr.flush()

  if use_fastmcp:
    try:
      fast_srv = server_mod.create_fastmcp_server(app)
      fast_srv.run(transport="stdio")
      return 0
    except ImportError as exc:
      sys.stderr.write(
          f"[em-tool-router-mcp] FastMCP unavailable ({exc});"
          " falling back to stdlib JSON-RPC mode.\n"
      )
      sys.stderr.flush()

  stdlib_srv = server_mod.create_stdlib_server(app)
  return stdlib_srv.run_stdio()


if __name__ == "__main__":
  raise SystemExit(main())
