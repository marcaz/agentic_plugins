#!/usr/bin/env python3
"""Dual-transport launcher for the `sigrity-simulation` MCP stdio server.

Enforces `PYTHONDONTWRITEBYTECODE=1` so running from a version-controlled tree
never leaves `__pycache__` directories behind, keeps `stdout` strictly pure
JSON-RPC 2.0, and selects `FastMCP` when `mcp` is installed or falls back
cleanly to `StdlibMcpServer` for Day-0 zero-dependency startup.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import importlib
import os
import pathlib
import sys
from typing import Any

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True


def sanitize_sys_path() -> None:
  """Ensures sibling modules import cleanly without shadowing `mcp` or stdlib."""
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

if __package__:
  server_mod: Any = importlib.import_module(f"{__package__}.server")
else:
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
  """Runs the `sigrity-simulation` stdio MCP server in FastMCP or stdlib mode."""
  parser = argparse.ArgumentParser(
      description="Launch the sigrity-simulation MCP stdio server."
  )
  parser.add_argument(
      "--transport-impl",
      choices=("auto", "fastmcp", "stdlib"),
      default=os.environ.get("SIGRITY_MCP_IMPL", "auto").strip().lower()
      or "auto",
      help="Select MCP transport implementation (default: auto).",
  )
  parser.add_argument(
      "--force-stdlib",
      action="store_true",
      help="Force zero-dependency stdlib JSON-RPC 2.0 mode.",
  )
  parser.add_argument(
      "--fake-host",
      action="store_true",
      help=(
          "Enable deterministic FakeHost mode (equivalent to"
          " SIGRITY_MCP_FAKE_HOST=1)."
      ),
  )
  args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))

  if args.fake_host:
    os.environ["SIGRITY_MCP_FAKE_HOST"] = "1"

  impl = "stdlib" if args.force_stdlib else args.transport_impl
  use_fastmcp = False
  unavailable_reason: str | None = None
  if impl == "fastmcp":
    use_fastmcp = True
  elif impl == "auto":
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
    server_mod.log_stderr(
        f"FastMCP unavailable ({unavailable_reason}); falling back to stdlib"
        " JSON-RPC 2.0 mode."
    )
  else:
    server_mod.log_stderr("Starting in stdlib JSON-RPC 2.0 mode.")
  stdlib_srv = server_mod.create_stdlib_server()
  return stdlib_srv.serve_stdio()


if __name__ == "__main__":
  raise SystemExit(main())
