#!/usr/bin/env python3
"""Dual-mode launcher for the `ansys-simulation` MCP stdio server.

Enforces `PYTHONDONTWRITEBYTECODE=1` so running directly from a read-only or
version-controlled plugin tree never creates `__pycache__` directories, strips
shadowing entries from `sys.path`, and uses `FastMCP` when `mcp` is installed
or falls back automatically to `StdlibMcpServer` for Day-0 zero-install startup.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import importlib
import os
import pathlib
import sys
from typing import TYPE_CHECKING

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True


def sanitize_sys_path() -> None:
  """Ensures `sys.path` resolves sibling modules without shadowing `mcp` or stdlib."""
  mcp_dir = str(pathlib.Path(__file__).resolve().parent)
  scripts_parent = str(pathlib.Path(__file__).resolve().parents[1])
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

if not TYPE_CHECKING and "server_mod" not in globals():
  import server as server_mod  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top


def _probe_fastmcp() -> tuple[bool, str | None]:
  """Probes whether `mcp.server.fastmcp.FastMCP` can be imported cleanly."""
  try:
    fastmcp_mod = importlib.import_module("mcp.server.fastmcp")
  except (ImportError, ValueError) as exc:
    exc_name = getattr(exc, "name", None) or ""
    if exc_name == "mcp" and "mcp" not in sys.modules:
      return False, None
    return False, " ".join(str(exc).splitlines()).strip()
  if getattr(fastmcp_mod, "FastMCP", None) is None:
    return False, "mcp.server.fastmcp does not define FastMCP"
  return True, None


def has_fastmcp() -> bool:
  """Returns True when `mcp.server.fastmcp` can be imported cleanly."""
  ok, _ = _probe_fastmcp()
  return ok


def main(argv: Sequence[str] | None = None) -> int:
  """Runs the `ansys-simulation` stdio MCP server in FastMCP or stdlib mode."""
  parser = argparse.ArgumentParser(
      description="Launch the ansys-simulation MCP stdio server."
  )
  parser.add_argument(
      "--transport-impl",
      choices=("auto", "fastmcp", "stdlib"),
      default=os.environ.get("ANSYS_SIM_MCP_IMPL", "auto").strip().lower()
      or "auto",
      help="Select MCP server implementation (default: auto).",
  )
  args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))

  use_fastmcp = False
  unavailable_reason: str | None = None
  if args.transport_impl == "fastmcp":
    use_fastmcp = True
  elif args.transport_impl == "auto":
    use_fastmcp, unavailable_reason = _probe_fastmcp()

  if use_fastmcp:
    try:
      fastmcp = server_mod.create_fastmcp_server()
    except ImportError as exc:
      unavailable_reason = " ".join(str(exc).splitlines()).strip()
    else:
      fastmcp.run()
      return 0

  if unavailable_reason:
    sys.stderr.write(
        f"[ansys-simulation-mcp] FastMCP unavailable ({unavailable_reason});"
        " falling back to stdlib JSON-RPC 2.0 mode.\n"
    )
  else:
    sys.stderr.write(
        "[ansys-simulation-mcp] Starting in stdlib JSON-RPC 2.0 mode.\n"
    )
  sys.stderr.flush()
  stdlib_srv = server_mod.create_stdlib_server()
  return stdlib_srv.serve_stdio()


if __name__ == "__main__":
  raise SystemExit(main())
