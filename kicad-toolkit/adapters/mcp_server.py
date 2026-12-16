"""Stdio MCP adapter for the KiCad toolkit CLI, run with Pilot's Python."""

import json
import os
from pathlib import Path
import subprocess
from typing import Annotated, Any

from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field, StrictBool

try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    from mcp.server.fastmcp import FastMCP


TOOLKIT = Path(__file__).resolve().parents[1] / "toolkit.py"
DEFAULT_KICAD_PYTHON = "C:/Program Files/KiCad/10.0/bin/python.exe"
LIVE_TOOLS = {"apply_candidate", "rollback_candidate"}
FAILURE_STATUSES = {"error", "rejected", "failed", "unavailable"}

JsonObject = dict[str, Any]
Source = Annotated[str, Field(description="Absolute path to the saved .kicad_pcb.")]
CONSTRAINTS_HELP = (
    "Trusted scope and budgets, separate from the plans. Use nets (exact names), "
    "protected_nets, movable (reference designators), layers (KiCad copper IDs), "
    "max_added_length_mm, max_added_vias, max_candidates, objective and max_rounds. "
    "Choose strategy (classic, dense or reroute, default dense), reroute_nets (exact "
    "additional net names), and repair_radius_mm (default 5). max_expansions sets the "
    "total routing expansion budget (default 100000). The rerouting scan has its own cap. "
    "For v2 placement, explicitly list all nonempty footprint pad nets in nets. "
    "Use per_net to set max_added_length_mm, max_added_vias, or both for exact net names. "
    "Each differential_pairs entry requires nets [p, n], width_mm, gap_mm, max_skew_mm "
    "and max_via_delta. Search options include beam_width (default 1), max_seconds "
    "(default 0 for unlimited), and workers (default 1)."
)
Constraints = Annotated[JsonObject, Field(description=CONSTRAINTS_HELP)]
OptionalConstraints = Annotated[JsonObject | None, Field(description=CONSTRAINTS_HELP)]
RerouteConstraints = Annotated[JsonObject | None, Field(description=(
    "This operation defaults strategy to reroute and requires that value. " + CONSTRAINTS_HELP
))]
Plans = Annotated[list[JsonObject], Field(description=(
    "Candidate plans with source_hash, exact net and objective. A v1 plan has optional "
    "edits, add, vias and moves. An offline v2 plan has version=2 and changes entries "
    "with net and optional edits, add and vias, one per exact net with the primary net first. "
    "Moves remain at the top level and angles are absolute degrees. For v2 placement, "
    "declare every nonempty pad net of the moved footprint in constraints.nets. Geometry uses "
    "integer nanometres. For a single candidate use a list with one entry."
))]
Output = Annotated[str, Field(description="New output directory outside the source project.")]
Confirm = Annotated[StrictBool, Field(description=(
    "Set to the JSON boolean true only after explicit user authorization for this live operation."
))]


def _result(payload: JsonObject, *, failed: bool = False) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=True))],
        structuredContent=payload,
        isError=failed,
    )


def _error(message: str) -> CallToolResult:
    return _result({"status": "error", "error": message}, failed=True)


def _invoke(operation: str, **arguments: Any) -> CallToolResult:
    if operation in LIVE_TOOLS and arguments.get("confirm") is not True:
        return _error("Live changes require explicit confirmation")

    python = os.environ.get("KICAD_PYTHON") or DEFAULT_KICAD_PYTHON
    try:
        request = json.dumps(arguments, ensure_ascii=True, allow_nan=False).encode("utf-8")
        process = subprocess.run(
            [python, "-B", str(TOOLKIT), operation, "--json"],
            input=request,
            capture_output=True,
        )
    except (OSError, ValueError) as error:
        return _error(str(error))

    try:
        payload = json.loads(process.stdout)
    except (UnicodeError, ValueError):
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("status"), str):
        details = process.stderr.decode("utf-8", errors="replace").strip()[-1200:]
        message = f"Toolkit {operation} returned no valid JSON result (exit {process.returncode})"
        return _error(f"{message}. {details}" if details else message)

    return _result(payload, failed=process.returncode != 0 or payload["status"] in FAILURE_STATUSES)


class ToolkitMCP(FastMCP):
    async def call_tool(self, name, arguments, *args, **kwargs):
        # Check the wire value before the SDK can parse a string such as "true".
        if name in LIVE_TOOLS and (arguments or {}).get("confirm") is not True:
            return _error("Live changes require explicit confirmation")
        return await super().call_tool(name, arguments, *args, **kwargs)


mcp = ToolkitMCP(
    "kicad-toolkit",
    instructions=(
        "Use disposable copies for repair and comparison. Review a fingerprinted candidate "
        "with validate_candidate or compare_candidates before applying it. Obtain explicit "
        "user authorization before setting confirm to true for a live operation."
    ),
)
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
COPY_OUTPUT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
LIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)


@mcp.tool(annotations=READ_ONLY)
def inspect_board(source: Source, constraints: OptionalConstraints = None) -> CallToolResult:
    """Read project and geometry fingerprints and board counts from a project copy."""
    return _invoke("inspect_board", source=source, constraints=constraints)


@mcp.tool(annotations=READ_ONLY)
def audit_board(source: Source, constraints: OptionalConstraints = None) -> CallToolResult:
    """Run DRC with zone refill and schematic parity and summarize open connections."""
    return _invoke("audit_board", source=source, constraints=constraints)


@mcp.tool(annotations=READ_ONLY)
def diagnose_net(source: Source, constraints: Constraints) -> CallToolResult:
    """Report unconnected endpoints and a proposal for the exact nets in constraints.nets."""
    return _invoke("diagnose_net", source=source, constraints=constraints)


@mcp.tool(annotations=READ_ONLY)
def plan_repair(source: Source, constraints: OptionalConstraints = None) -> CallToolResult:
    """Return one fingerprinted repair proposal for review."""
    return _invoke("plan_repair", source=source, constraints=constraints)


@mcp.tool(annotations=READ_ONLY)
def generate_candidates(source: Source, constraints: OptionalConstraints = None) -> CallToolResult:
    """Generate fingerprinted proposals for review within the trusted scope and budgets."""
    return _invoke("generate_candidates", source=source, constraints=constraints)


@mcp.tool(annotations=READ_ONLY)
def analyze_blockers(source: Source, constraints: OptionalConstraints = None) -> CallToolResult:
    """Report routing obstacles and reroute eligibility for the saved project."""
    return _invoke("analyze_blockers", source=source, constraints=constraints)


@mcp.tool(annotations=READ_ONLY)
def plan_reroute(source: Source, constraints: RerouteConstraints = None) -> CallToolResult:
    """Return unvalidated, fingerprinted v2 proposals for local copper replacements."""
    limits = {"strategy": "reroute", **(constraints or {})}
    return _invoke("plan_reroute", source=source, constraints=limits)


@mcp.tool(annotations=READ_ONLY)
def analyze_electrical_constraints(source: Source, constraints: OptionalConstraints = None) -> CallToolResult:
    """Measure per-net copper, check specified differential pairs and flag return-path concerns."""
    return _invoke("analyze_electrical_constraints", source=source, constraints=constraints)


@mcp.tool(annotations=READ_ONLY)
def profile_optimization(source: Source, constraints: OptionalConstraints = None) -> CallToolResult:
    """Run offline optimization on disposable copies and report search counters and timings."""
    return _invoke("profile_optimization", source=source, constraints=constraints)


@mcp.tool(annotations=COPY_OUTPUT)
def optimize_board(
    source: Source, constraints: OptionalConstraints = None, out: Output | None = None
) -> CallToolResult:
    """Evaluate repair proposals independently and optionally export the validated project copy."""
    return _invoke("optimize_board", source=source, constraints=constraints, out=out)


@mcp.tool(annotations=COPY_OUTPUT)
def compare_candidates(
    source: Source, plans: Plans, constraints: OptionalConstraints = None, out: Output | None = None
) -> CallToolResult:
    """Validate supplied plans against the same snapshot and optionally export the winning copy."""
    return _invoke("compare_candidates", source=source, plans=plans, constraints=constraints, out=out)


@mcp.tool(annotations=COPY_OUTPUT)
def validate_candidate(
    source: Source, plans: Plans, constraints: OptionalConstraints = None, out: Output | None = None
) -> CallToolResult:
    """Validate one fingerprinted plan on a copy and optionally export the passing project."""
    return _invoke("validate_candidate", source=source, plans=plans, constraints=constraints, out=out)


@mcp.tool(annotations=LIVE)
def apply_candidate(
    source: Source, plans: Plans, constraints: OptionalConstraints = None, confirm: Confirm = False
) -> CallToolResult:
    """Apply one reviewed additive candidate to the matching open PCB after explicit approval."""
    return _invoke("apply_candidate", source=source, plans=plans, constraints=constraints, confirm=confirm)


@mcp.tool(annotations=LIVE)
def rollback_candidate(source: Source, receipt: str, confirm: Confirm = False) -> CallToolResult:
    """Roll back an applied repair using its receipt after explicit approval."""
    return _invoke("rollback_candidate", source=source, receipt=receipt, confirm=confirm)


@mcp.tool(annotations=READ_ONLY)
def run_benchmark(
    constraints: Annotated[JsonObject | None, Field(description=(
        "For quick or full mode use repeats, fixture, demos_dir and applicable trusted "
        "repair limits. For the fixed synthetic classic/dense suite supply only "
        '{"mode":"blocked"}.'
    ))] = None,
) -> CallToolResult:
    """Benchmark repairs on disposable project copies."""
    return _invoke("run_benchmark", constraints=constraints)


@mcp.tool(annotations=READ_ONLY)
def doctor() -> CallToolResult:
    """Report availability of the KiCad engine, CLI and Pilot dependencies."""
    return _invoke("doctor")


if __name__ == "__main__":
    mcp.run(transport="stdio")
