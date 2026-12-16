from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import report
from .bom import read_bom
from .service import PriceService

app = typer.Typer(help="Electronic component price, stock and lead-time checker.", no_args_is_help=True)
console = Console()

SourceOpt = typer.Option(None, "--source", "-s", help="digikey, mouser, nexar (repeatable). Default: all configured except nexar.")


def _sources(svc: PriceService, source: Optional[list[str]], nexar: bool) -> Optional[list[str]]:
    if not nexar:
        return source
    return list(dict.fromkeys((source or svc.default_sources()) + ["nexar"]))


def _warn(res) -> None:
    for w in res.warnings:
        console.print(f"[yellow]! {w}[/yellow]")
    if res.calls:
        console.print("[dim]API calls: " + ", ".join(f"{k}={v}" for k, v in res.calls.items()) + "[/dim]")


def _local(iso: str | None) -> str:
    """UTC ISO timestamp -> local 'MM-DD HH:MM'."""
    if not iso:
        return ""
    from datetime import datetime
    return datetime.fromisoformat(iso).astimezone().strftime("%m-%d %H:%M")


def _fmt(v, nd=4):
    if v is None or v == "":
        return "-"
    if isinstance(v, float):
        return f"{v:.{nd}f}".rstrip("0").rstrip(".")
    return str(v)


@app.command()
def price(
    mpns: list[str] = typer.Argument(..., help="Manufacturer part numbers"),
    qty: int = typer.Option(1, "--qty", "-q", help="Quantity to price at"),
    source: Optional[list[str]] = SourceOpt,
    nexar: bool = typer.Option(False, "--nexar", help="Also query Nexar/Octopart (uses quota)"),
    refresh: bool = typer.Option(False, "--refresh", help="Ignore the cache"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Price one or more parts across distributors."""
    svc = PriceService()
    res = svc.lookup(mpns, _sources(svc, source, nexar), refresh=refresh)
    rows = report.part_comparison(res, qty, svc.settings.currency)
    if as_json:
        print(json.dumps(rows, indent=2))
        return
    for r in rows:
        t = Table(title=f"{r['mpn']}  (qty {qty})", title_justify="left")
        for c in ("seller", "manufacturer", "dist PN", "pkg", "stock", "notes", "MOQ", "lead wk", "lifecycle",
                  "order", "unit", "ext", "cur", "age"):
            t.add_column(c)
        best = r["best"]
        for o in r["offers"]:
            mark = "bold green" if best and o["dist_pn"] == best["dist_pn"] and o["seller"] == best["seller"] else None
            t.add_row(o["seller"], o["manufacturer"][:20], o["dist_pn"], o["packaging"][:14], _fmt(o["stock"]),
                      o["note"] or "", _fmt(o["moq"]),
                      _fmt(o["lead_weeks"]), o["lifecycle"], _fmt(o.get("order_qty")), _fmt(o.get("unit_price")),
                      _fmt(o.get("ext_price"), 2), o["currency"], _local(o["fetched_at"]),
                      style=mark)
        if not r["offers"]:
            t.add_row("[red]not found[/red]", *[""] * 13)
        console.print(t)
    _warn(res)


@app.command()
def bom(
    file: Path = typer.Argument(..., exists=True, help="Altium BOM export (.xlsx or .csv)"),
    boards: int = typer.Option(1, "--boards", "-b", help="Number of boards to build"),
    source: Optional[list[str]] = SourceOpt,
    nexar: bool = typer.Option(False, "--nexar", help="Also query Nexar/Octopart (uses quota)"),
    refresh: bool = typer.Option(False, "--refresh"),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Report path (default: <bom>_pricing.xlsx)"),
    no_report: bool = typer.Option(False, "--no-report", help="Don't write the XLSX report"),
):
    """Price a whole BOM for N boards and write an XLSX report."""
    svc = PriceService()
    b = read_bom(file)
    console.print(f"[dim]{b.path.name} / sheet '{b.sheet}': {len(b.lines)} unique MPNs; columns {b.columns}[/dim]")
    res = svc.lookup([l.mpn for l in b.lines], _sources(svc, source, nexar), refresh=refresh)
    rep = report.bom_report(b, res, boards, svc.settings.currency)
    t = Table(title=f"{b.path.name} x {boards} boards", title_justify="left")
    for c in ("designators", "MPN", "need", "seller", "unit", "ext", "stock", "lead wk", "flags"):
        t.add_column(c, overflow="fold")
    for r in rep["lines"]:
        style = "red" if any(x in r["flags"] for x in ("not found", "no price", "lifecycle", "no seller")) else \
            ("yellow" if r["flags"] else None)
        t.add_row(r["designators"][:24], r["mpn"], str(r["need"]), r.get("seller", "-"), _fmt(r.get("unit_price")),
                  _fmt(r.get("ext_price"), 2), _fmt(r.get("stock")), _fmt(r.get("lead_weeks")), r["flags"], style=style)
    console.print(t)
    s = rep["summary"]
    console.print(f"[bold]Total {s['total_cost']} {s['currency']}  ({s['cost_per_board']} per board), "
                  f"{s['priced']}/{s['unique_parts']} parts priced[/bold]")
    if s["lines_without_mpn"]:
        console.print(f"[yellow]Lines without MPN: {s['lines_without_mpn']}[/yellow]")
    _warn(res)
    if not no_report:
        path = out or b.path.with_name(b.path.stem + "_pricing.xlsx")
        report.write_bom_xlsx(rep, res, b, path)
        console.print(f"Report: {path}")


@app.command()
def history(mpn: str, days: int = typer.Option(90, "--days"), qty: int = typer.Option(1, "--qty")):
    """Show stored price/stock history for a part (no API calls)."""
    svc = PriceService(providers=[])
    rows = report.history(svc.db, mpn, days, qty, svc.settings.currency)
    t = Table(title=f"{mpn} history (qty {qty})", title_justify="left")
    for c in ("when", "source", "best seller", "unit", "cur", "stock", "lead wk", "lifecycle"):
        t.add_column(c)
    for r in rows:
        t.add_row(r["fetched_at"].replace("T", " ")[:16], r["source"], r["best_seller"] or "-", _fmt(r["unit_price"]),
                  r["currency"] or "", _fmt(r["stock"]), _fmt(r["lead_weeks"]), r["lifecycle"])
    console.print(t if rows else f"No history for {mpn}")


@app.command()
def changes(
    targets: list[str] = typer.Argument(..., help="A BOM file and/or MPNs"),
    days: int = typer.Option(7, "--days", help="Compare with data at least this many days old"),
    qty: int = typer.Option(1, "--qty"),
    threshold: float = typer.Option(10.0, "--threshold", help="Price change % to report"),
):
    """Report price, stock, lead-time and lifecycle changes from stored history (no API calls)."""
    svc = PriceService(providers=[])
    alerts = report.changes(svc.db, expand_targets(targets), days, qty, svc.settings.currency, threshold)
    if not alerts:
        console.print("No significant changes.")
    for a in alerts:
        console.print(f"[bold]{a['mpn']}[/bold] ({a['source']}, {a['since'][:10]} -> {a['now'][:10]}): "
                      + "; ".join(a["changes"]))


@app.command()
def quota():
    """API calls used today per source."""
    svc = PriceService()
    t = Table(title="API usage today (UTC)", title_justify="left")
    for c in ("source", "configured", "used", "budget"):
        t.add_column(c)
    for u in svc.usage():
        t.add_row(u["source"] + (" (opt-in)" if u["opt_in"] else ""), "yes" if u["configured"] else "no",
                  str(u["used_today"]), str(u["daily_budget"]))
    console.print(t)


def expand_targets(targets: list[str]) -> list[str]:
    mpns: list[str] = []
    for t in targets:
        if t.lower().endswith((".xlsx", ".csv")) and Path(t).exists():
            mpns += [l.mpn for l in read_bom(t).lines]
        else:
            mpns.append(t)
    return mpns


if __name__ == "__main__":
    app()
