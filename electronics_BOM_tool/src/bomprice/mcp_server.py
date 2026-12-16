"""MCP server (stdio) exposing the price checker to Claude Code / Claude Desktop."""
from __future__ import annotations

import logging
import sys

try:  # mcp SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp SDK 1.x
    from mcp.server.fastmcp import FastMCP as _Server

from . import report
from .bom import read_bom
from .cli import expand_targets
from .service import PriceService

logging.basicConfig(stream=sys.stderr, level=logging.WARNING)  # stdout belongs to the MCP protocol

mcp = _Server(
    "bomprice",
    instructions="Use for part prices, stock, lead times, lifecycle and price history (DigiKey, Mouser, Nexar), "
                 "including Altium BOMs. Data comes from DigiKey and Mouser "
                 "(Nexar/Octopart on request). Prices are in the configured currency, excluding VAT and shipping.",
)
_svc: PriceService | None = None


def svc() -> PriceService:
    global _svc
    if _svc is None:
        _svc = PriceService()
    return _svc


@mcp.tool()
def get_price(mpns: list[str], qty: int = 1, sources: list[str] | None = None, refresh: bool = False) -> dict:
    """Live price, stock, lead time and lifecycle for manufacturer part numbers across distributors.

    Results are cached for 24 h (Nexar 7 days); set refresh=True only when the user asks for fresh data.
    sources: any of "digikey", "mouser", "nexar". Default is every configured source except nexar,
    which has a small quota: include it only when the user asks for a wider market / supply-risk view.
    qty: quantity to price at; each offer gets order_qty, unit_price and ext_price at that quantity.
    """
    s = svc()
    res = s.lookup(mpns, sources, refresh=refresh)
    return {
        "currency": s.settings.currency,
        "qty": qty,
        "parts": report.part_comparison(res, qty, s.settings.currency),
        "warnings": res.warnings,
        "api_calls": res.calls,
    }


@mcp.tool()
def check_bom(file_path: str, boards: int = 1, sources: list[str] | None = None, refresh: bool = False,
              write_report: bool = True, only_flagged: bool = False) -> dict:
    """Price an Altium BOM export (.xlsx/.csv) for a number of boards.

    Returns a summary (total cost, cost per board, parts not found, low stock, lifecycle risk, single source)
    and one row per unique MPN with the cheapest suitable offer. Writes <bom>_pricing.xlsx next to the BOM
    unless write_report is False. only_flagged=True returns only lines that have a problem flag.
    """
    s = svc()
    b = read_bom(file_path)
    res = s.lookup([l.mpn for l in b.lines], sources, refresh=refresh)
    rep = report.bom_report(b, res, boards, s.settings.currency)
    if write_report:
        out = b.path.with_name(b.path.stem + "_pricing.xlsx")
        try:
            report.write_bom_xlsx(rep, res, b, out)
            rep["summary"]["report_file"] = str(out)
        except PermissionError:
            rep["summary"]["warnings"].append(f"Could not write {out} (open in Excel?)")
    keep = ("designators", "mpn", "need", "seller", "dist_pn", "order_qty", "unit_price", "ext_price",
            "stock", "lead_weeks", "lifecycle", "flags")
    lines = [{k: r.get(k) for k in keep} for r in rep["lines"] if r["flags"] or not only_flagged]
    return {"summary": rep["summary"], "lines": lines}


@mcp.tool()
def price_history(mpn: str, days: int = 90, qty: int = 1) -> list[dict]:
    """Stored price/stock/lead-time snapshots for a part, oldest first. No API calls."""
    s = svc()
    return report.history(s.db, mpn, days, qty, s.settings.currency)


@mcp.tool()
def price_changes(targets: list[str], days: int = 7, qty: int = 1, threshold_pct: float = 10.0) -> list[dict]:
    """Changes in price (>= threshold_pct), stock, lead time or lifecycle versus data at least `days` old.

    targets: MPNs and/or a BOM file path. Uses stored history only (no API calls); run check_bom or
    get_price first to record a fresh snapshot.
    """
    s = svc()
    return report.changes(s.db, expand_targets(targets), days, qty, s.settings.currency, threshold_pct)


@mcp.tool()
def api_usage() -> list[dict]:
    """API calls used today (UTC) and daily budget per distributor source."""
    return svc().usage()


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
