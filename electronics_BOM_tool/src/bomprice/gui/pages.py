"""NiceGUI pages: BOM check, quick check, history, quota chips.

Everything runs in-process on the existing service layer. Long lookups run in ``run.io_bound`` as
app-level background tasks registered in ``JobManager``, so they survive a page reload; each page
polls the job with ``ui.timer`` and never gets touched from the worker thread.
"""
from __future__ import annotations

import html
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path

from nicegui import app, background_tasks, run, ui

from .. import report
from ..bom import read_bom
from ..models import mpn_key
from ..service import LookupResult, PriceService
from .jobs import Job, JobBusy, JobManager

jobs = JobManager()
_svc: PriceService | None = None

BAD = r"not found|no price|lifecycle risk|no seller"
WARN = r"low stock|single source|broker only|other manufacturer|priced in"

CSS = """
.cell-bad  { background-color: #f8cbad !important; }
.cell-warn { background-color: #fff2cc !important; }
.cell-info { background-color: #e2efda !important; }
.row-best  { font-weight: 600; background-color: #e2efda !important; }
body.body--dark .cell-bad  { background-color: #6b2b17 !important; }
body.body--dark .cell-warn { background-color: #5c4a12 !important; }
body.body--dark .cell-info, body.body--dark .row-best { background-color: #2f4a22 !important; }
.nicegui-aggrid .ag-cell { line-height: 1.4; }
"""

FLAG_RULES = {
    "cell-bad": f"!!x && /{BAD}/.test(x)",
    "cell-warn": f"!!x && !/{BAD}/.test(x) && /{WARN}/.test(x)",
    "cell-info": f"!!x && !/{BAD}|{WARN}/.test(x)",
}
NUM = {"filter": "agNumberColumnFilter", "type": "numericColumn"}
DEFAULT_COL = {"sortable": True, "filter": "agTextColumnFilter", "floatingFilter": True, "resizable": True,
               "minWidth": 80}
LABELS = {"digikey": "DigiKey", "mouser": "Mouser", "nexar": "Nexar"}


def svc() -> PriceService:
    global _svc
    if _svc is None:
        _svc = PriceService()
    return _svc


def uploads_dir() -> Path:
    return Path(svc().settings.db_path).parent / "uploads"


def _local(iso: str | None) -> str:
    if not iso:
        return ""
    return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M")


def _num(v):
    return None if v in (None, "") else v


# --- background work (no UI access here) -------------------------------------------
async def _run_job(job: Job, work) -> None:
    s = svc()
    try:
        result = await run.io_bound(work, job)
    except Exception as e:  # noqa: BLE001 - shown in the page, secrets redacted
        jobs.finish(job, error=s._redact(f"{type(e).__name__}: {e}"))
    else:
        jobs.finish(job, result)
    finally:
        if job.running:  # cancelled by shutdown
            jobs.finish(job, error="stopped")


def _bom_work(job: Job) -> dict:
    s, p = svc(), job.params
    b = read_bom(p["path"])
    res = s.lookup([l.mpn for l in b.lines], p["sources"], refresh=p["refresh"],
                   on_progress=job.update, cancel=job.should_cancel)
    rep = report.bom_report(b, res, p["boards"], s.settings.currency)
    for line, row in zip(b.lines, rep["lines"]):
        row["key"] = line.key
    return {"bom": b, "res": res, "report": rep}


def _quick_work(job: Job) -> dict:
    s, p = svc(), job.params
    res = s.lookup(p["mpns"], p["sources"], refresh=p["refresh"], on_progress=job.update, cancel=job.should_cancel)
    return {"res": res, "rows": report.part_comparison(res, p["qty"], s.settings.currency)}


def start_job(kind: str, work, **params) -> Job | None:
    try:
        job = jobs.start(kind, **params)
    except JobBusy as e:
        ui.notify(str(e), type="warning")
        return None
    background_tasks.create(_run_job(job, work), name=f"bomprice {kind} lookup")
    return job


def parse_mpns(text: str) -> list[str]:
    """One MPN per line or separated by spaces/tabs/semicolons (commas stay: 'TJA1051TK/3,118')."""
    return [t for t in re.split(r"[\s;]+", text or "") if t]


def recent_uploads(limit: int = 10) -> dict[str, str]:
    d = uploads_dir()
    if not d.exists():
        return {}
    files = sorted((f for f in d.glob("*/*") if f.suffix.lower() in (".xlsx", ".csv")),
                   key=lambda f: f.stat().st_mtime, reverse=True)[:limit]
    return {str(f): f"{f.name}  ({datetime.fromtimestamp(f.stat().st_mtime):%m-%d %H:%M})" for f in files}


# --- offers drawer -------------------------------------------------------------------
def offer_rows(res: LookupResult, key: str, qty: int, best: dict | None) -> list[dict]:
    rows = []
    offers = sorted(res.offers.get(key, []), key=lambda o: report._sort_key(o, qty))
    for o in offers:
        d = o.to_dict(qty)
        link = (f'<a href="{html.escape(d["url"])}" target="_blank" rel="noopener noreferrer">open</a>'
                if d["url"].startswith(("http://", "https://")) else "")
        rows.append({
            "best": bool(best and d["seller"] == best.get("seller") and d["dist_pn"] == best.get("dist_pn")),
            "seller": d["seller"], "source": d["source"], "manufacturer": d["manufacturer"], "mpn": d["mpn"],
            "dist_pn": d["dist_pn"], "packaging": d["packaging"], "stock": _num(d["stock"]), "moq": d["moq"],
            "lead_weeks": _num(d["lead_weeks"]), "lifecycle": d["lifecycle"], "order_qty": d.get("order_qty"),
            "unit_price": d.get("unit_price"), "ext_price": d.get("ext_price"), "currency": d["currency"],
            "breaks": "  ·  ".join(f"{q}: {p:g}" for q, p in d["price_breaks"]),
            "note": d["note"], "fetched": _local(d["fetched_at"]), "link": link,
        })
    return rows


OFFER_COLS = [
    {"field": "seller", "pinned": "left", "minWidth": 110},
    {"field": "source", "maxWidth": 95},
    {"field": "stock", **NUM},
    {"field": "unit_price", "headerName": "Unit", **NUM},
    {"field": "order_qty", "headerName": "Order", **NUM},
    {"field": "ext_price", "headerName": "Ext", **NUM},
    {"field": "currency", "headerName": "Cur", "maxWidth": 80},
    {"field": "breaks", "headerName": "Price breaks (qty: unit)", "minWidth": 260, "wrapText": True,
     "autoHeight": True},
    {"field": "moq", "headerName": "MOQ", **NUM},
    {"field": "lead_weeks", "headerName": "Lead wk", **NUM},
    {"field": "lifecycle", "cellClassRules": {"cell-bad": "!!x && /obsolete|discontinu|nrnd|not recommended|end of life|eol|last time/i.test(x)"}},
    {"field": "manufacturer"},
    {"field": "mpn", "headerName": "MPN"},
    {"field": "dist_pn", "headerName": "Dist. PN"},
    {"field": "packaging"},
    {"field": "note", "minWidth": 160, "wrapText": True, "autoHeight": True},
    {"field": "fetched"},
    {"field": "link", "headerName": "", "filter": False, "sortable": False, "maxWidth": 70},
]


class OfferDrawer:
    def __init__(self) -> None:
        self.drawer = ui.right_drawer(value=False, fixed=True, bordered=True).props("width=900 overlay elevated")
        with self.drawer:
            with ui.row().classes("w-full items-center no-wrap"):
                self.title = ui.label().classes("text-h6")
                ui.space()
                ui.button(icon="close", on_click=lambda: self.drawer.set_value(False)).props("flat round dense")
            self.sub = ui.label().classes("text-body2 text-grey-8")
            self.status = ui.row().classes("gap-1")
            self.grid = ui.aggrid({
                "columnDefs": OFFER_COLS, "rowData": [], "defaultColDef": DEFAULT_COL,
                "rowClassRules": {"row-best": "data.best"}, "tooltipShowDelay": 300,
            }, html_columns=[len(OFFER_COLS) - 1], auto_size_columns=False).classes("w-full h-[70vh]")
            ui.label("Bold green row = offer used for pricing (manufacturer and authorized sellers preferred). "
                     "Shift-click headers to sort by several columns.").classes("text-caption text-grey-7")

    def show(self, res: LookupResult, key: str, qty: int, title: str, subtitle: str, best: dict | None) -> None:
        self.title.text = title
        self.sub.text = subtitle
        self.status.clear()
        with self.status:
            for src, st in res.status.get(key, {}).items():
                color = {"fresh": "positive", "cached": "primary", "stale": "warning",
                         "missing": "negative", "error": "negative", "cancelled": "grey"}.get(st, "grey")
                ui.badge(f"{LABELS.get(src, src)}: {st}", color=color)
        rows = offer_rows(res, key, qty, best)
        self.grid.options["rowData"] = rows
        self.grid.update()
        if not rows:
            ui.notify(f"No offers stored for {title}", type="info")
        self.drawer.set_value(True)


# --- page ----------------------------------------------------------------------------
@ui.page("/", title="bomprice")
async def index() -> None:
    s = svc()
    user = app.storage.user
    for k, v in (("refresh", False), ("quick_mpns", "")):
        user.setdefault(k, v)
    ui.add_css(CSS)
    state: dict = {"rendered": {}, "bom_path": None}

    # header ------------------------------------------------------------------
    with ui.header(elevated=True).classes("items-center gap-4 py-1"):
        ui.label("bomprice").classes("text-h6")
        with ui.tabs().props("inline-label dense") as tabs:
            t_bom = ui.tab("BOM check", icon="table_view")
            t_quick = ui.tab("Quick check", icon="bolt")
            t_hist = ui.tab("History", icon="show_chart")
        ui.space()
        quota = ui.row().classes("gap-1 items-center")

    def refresh_quota() -> None:
        quota.clear()
        with quota:
            for u in s.usage():
                if not u["configured"]:
                    continue
                used, budget = u["used_today"], u["daily_budget"]
                frac = used / budget if budget else 1
                color = "negative" if frac >= 0.9 else "warning" if frac >= 0.6 else "positive"
                name = LABELS.get(u["source"], u["source"])
                with ui.chip(f"{name} {used}/{budget}", color=color, text_color="white").props("dense square"):
                    ui.tooltip(f"{name}: API {'parts' if u['source'] == 'nexar' else 'calls'} used today (UTC) "
                               f"/ daily budget" + (" - opt-in, small quota" if u["opt_in"] else ""))

    drawer = OfferDrawer()

    # sources + job strip (shared by BOM and quick check) ---------------------
    with ui.column().classes("w-full gap-1") as controls:
        with ui.row().classes("items-center gap-4"):
            ui.label("Sources:").classes("text-weight-medium")
            src_boxes: dict[str, ui.checkbox] = {}
            saved = user.get("sources")
            for p in s.providers:
                label = LABELS.get(p.name, p.name) + (" (opt-in, uses quota)" if p.opt_in else "")
                default = p.configured() and not p.opt_in
                cb = ui.checkbox(label, value=(p.name in saved) if saved is not None and p.configured() else default)
                if not p.configured():
                    cb.disable()
                    cb.tooltip("No credentials in .env")
                src_boxes[p.name] = cb
            refresh = ui.checkbox("Ignore cache (fresh API calls)").bind_value(user, "refresh")
            refresh.tooltip("Results are normally reused for 24 h (Nexar 7 days)")
        with ui.row().classes("w-full items-center gap-3") as strip:
            progress = ui.linear_progress(value=0, show_value=False, size="12px").classes("w-96")
            prog_label = ui.label().classes("text-body2 font-mono")
            cancel_btn = ui.button("Cancel", icon="stop", color="negative",
                                   on_click=lambda: jobs.current and jobs.current.cancel()).props("dense")
        strip.set_visibility(False)

    def chosen_sources() -> list[str]:
        src = [n for n, cb in src_boxes.items() if cb.value and cb.enabled]
        user["sources"] = src
        return src

    run_buttons: list[ui.button] = []

    with ui.tab_panels(tabs, value=t_bom, on_change=lambda e: controls.set_visibility(e.value not in (t_hist, t_hist.props.get("name")))) \
            .classes("w-full"):
        # BOM check ----------------------------------------------------------
        with ui.tab_panel(t_bom).classes("gap-2"):
            with ui.row().classes("items-end gap-4 w-full"):
                async def on_upload(e) -> None:
                    name = Path(e.file.name).name
                    if Path(name).suffix.lower() not in (".xlsx", ".csv"):
                        ui.notify("Choose an .xlsx or .csv BOM export", type="warning")
                        return
                    folder = uploads_dir() / time.strftime("%Y%m%d-%H%M%S")
                    folder.mkdir(parents=True, exist_ok=True)
                    dest = folder / name
                    dest.write_bytes(await e.file.read())
                    recent.set_options(recent_uploads())
                    recent.value = str(dest)  # triggers select_bom
                    upload.reset()

                upload = ui.upload(label="Altium BOM (.xlsx / .csv)", auto_upload=True, on_upload=on_upload,
                                   max_file_size=20_000_000).props('accept=".xlsx,.csv" flat bordered') \
                    .classes("w-72")
                with ui.column().classes("gap-1"):
                    recent = ui.select(recent_uploads(), label="or pick a recent upload",
                                       on_change=lambda e: select_bom(e.value)).classes("w-96")
                    bom_info = ui.label("No BOM loaded").classes("text-body2 text-grey-8")
                boards = ui.number("Boards", value=user.get("boards", 1), min=1, step=1, format="%d",
                                   on_change=lambda e: user.update(boards=int(e.value or 1))).classes("w-24")
                run_bom_btn = ui.button("Run", icon="play_arrow", on_click=lambda: run_bom())
                run_buttons.append(run_bom_btn)
                dl_btn = ui.button("Download XLSX", icon="download", on_click=lambda: download()).props("outline")
                dl_btn.disable()
            bom_summary = ui.row().classes("items-center gap-2 w-full")
            bom_warn = ui.column().classes("gap-0")
            bom_grid = ui.aggrid({
                "columnDefs": [
                    {"field": "flags", "headerName": "Flags", "cellClassRules": FLAG_RULES, "minWidth": 230,
                     "tooltipField": "flags", "pinned": "left"},
                    {"field": "mpn", "headerName": "MPN", "minWidth": 170, "pinned": "left",
                     "cellClassRules": {"cell-bad": "data.flags.includes('not found')"}},
                    {"field": "designators", "tooltipField": "designators", "minWidth": 120},
                    {"field": "manufacturer", "minWidth": 120},
                    {"field": "need", **NUM},
                    {"field": "seller", "minWidth": 100},
                    {"field": "unit_price", "headerName": "Unit", **NUM},
                    {"field": "ext_price", "headerName": "Ext", **NUM},
                    {"field": "currency", "headerName": "Cur", "maxWidth": 80},
                    {"field": "stock", **NUM,
                     "cellClassRules": {"cell-warn": "data.flags.includes('low stock')"}},
                    {"field": "lead_weeks", "headerName": "Lead wk", **NUM},
                    {"field": "lifecycle", "cellClassRules": {"cell-bad": "data.flags.includes('lifecycle risk')"}},
                    {"field": "order_qty", "headerName": "Order", **NUM},
                    {"field": "dist_pn", "headerName": "Dist. PN"},
                    {"field": "note", "tooltipField": "note"},
                    {"field": "description", "tooltipField": "description", "minWidth": 200},
                ],
                "rowData": [], "defaultColDef": DEFAULT_COL, "tooltipShowDelay": 300,
                "overlayNoRowsTemplate": "Upload a BOM and press Run. Click a row to see every offer.",
            }, auto_size_columns=False).classes("w-full h-[62vh]")
            bom_grid.on("cellClicked", lambda e: open_bom_line(e.args.get("data") or {}), ["data"])

        # quick check ----------------------------------------------------------
        with ui.tab_panel(t_quick).classes("gap-2"):
            with ui.row().classes("items-start gap-4 w-full"):
                mpn_text = ui.textarea("Manufacturer part numbers", placeholder="one per line, e.g.\nSTM32H743VIH6\nTJA1051TK/3,118") \
                    .bind_value(user, "quick_mpns").props("outlined autogrow").classes("w-96")
                with ui.column().classes("gap-2"):
                    q_qty = ui.number("Quantity", value=user.get("quick_qty", 1), min=1, step=1, format="%d",
                                      on_change=lambda e: user.update(quick_qty=int(e.value or 1))).classes("w-28")
                    run_quick_btn = ui.button("Check prices", icon="play_arrow", on_click=lambda: run_quick())
                    run_buttons.append(run_quick_btn)
            quick_warn = ui.column().classes("gap-0")
            quick_grid = ui.aggrid({
                "columnDefs": [
                    {"field": "mpn", "headerName": "MPN", "minWidth": 170, "pinned": "left",
                     "cellClassRules": {"cell-bad": "data.offers === 0"}},
                    {"field": "seller", "headerName": "Best seller"},
                    {"field": "unit_price", "headerName": "Unit", **NUM},
                    {"field": "order_qty", "headerName": "Order", **NUM},
                    {"field": "ext_price", "headerName": "Ext", **NUM},
                    {"field": "currency", "headerName": "Cur", "maxWidth": 80},
                    {"field": "stock", **NUM, "cellClassRules": {"cell-warn": "x !== null && x < data.qty"}},
                    {"field": "lead_weeks", "headerName": "Lead wk", **NUM},
                    {"field": "lifecycle", "cellClassRules": {"cell-bad": "!!x && /obsolete|discontinu|nrnd|not recommended|end of life|eol|last time/i.test(x)"}},
                    {"field": "offers", "headerName": "# offers", **NUM},
                    {"field": "status", "minWidth": 200},
                    {"field": "note", "tooltipField": "note"},
                ],
                "rowData": [], "defaultColDef": DEFAULT_COL,
                "overlayNoRowsTemplate": "Paste part numbers and press Check prices. Click a row for all offers.",
            }, auto_size_columns=False).classes("w-full h-[55vh]")
            quick_grid.on("cellClicked", lambda e: open_quick_line(e.args.get("data") or {}), ["data"])

        # history --------------------------------------------------------------
        with ui.tab_panel(t_hist).classes("gap-2"):
            with ui.row().classes("items-end gap-4"):
                h_part = ui.select([], label="Part (cached)", with_input=True,
                                   on_change=lambda: load_history()).classes("w-72")
                h_days = ui.number("Days", value=90, min=1, step=1, format="%d",
                                   on_change=lambda: load_history()).classes("w-24")
                h_qty = ui.number("Qty", value=1, min=1, step=1, format="%d",
                                  on_change=lambda: load_history()).classes("w-24")
            chart = ui.echart({
                "tooltip": {"trigger": "axis"}, "legend": {"top": 0},
                "grid": {"left": 70, "right": 70, "top": 40, "bottom": 70},
                "xAxis": {"type": "time"},
                "yAxis": [{"type": "value", "name": f"Unit price ({s.settings.currency})", "scale": True},
                          {"type": "value", "name": "Stock", "scale": True, "splitLine": {"show": False}}],
                "dataZoom": [{"type": "inside"}, {"type": "slider"}],
                "series": [],
            }).classes("w-full h-96")
            h_table = ui.table(columns=[
                {"name": c, "label": l, "field": c, "sortable": True, "align": "left"} for c, l in (
                    ("when", "When"), ("source", "Source"), ("best_seller", "Best seller"),
                    ("unit_price", "Unit"), ("currency", "Cur"), ("stock", "Stock"),
                    ("lead_weeks", "Lead wk"), ("lifecycle", "Lifecycle"))
            ], rows=[], pagination=10).props("dense flat bordered").classes("w-full")
            ui.separator()
            with ui.row().classes("items-end gap-4"):
                ui.label("Changes across all cached parts").classes("text-subtitle1")
                c_days = ui.number("vs. data at least N days old", value=7, min=0, step=1, format="%d").classes("w-52")
                c_thr = ui.number("Price change %", value=10, min=0, step=1).classes("w-32")
                ui.button("Check changes", icon="compare_arrows", on_click=lambda: load_changes()).props("outline")
            c_table = ui.table(columns=[
                {"name": c, "label": l, "field": c, "sortable": True, "align": "left"} for c, l in (
                    ("mpn", "Part"), ("source", "Source"), ("since", "Since"), ("now", "Now"), ("changes", "Changes"))
            ], rows=[], pagination=15).props("dense flat bordered").classes("w-full")
            c_note = ui.label().classes("text-caption text-grey-7")

    # --- BOM handlers ---------------------------------------------------------
    async def select_bom(path: str | None) -> None:
        if not path:
            return
        try:
            b = await run.io_bound(read_bom, path)
        except Exception as e:  # noqa: BLE001
            state["bom_path"] = None
            bom_info.text = f"Cannot read BOM: {e}"
            ui.notify(f"Cannot read BOM: {e}", type="negative")
            return
        state["bom_path"] = path
        extra = f", {len(b.no_mpn)} lines without MPN" if b.no_mpn else ""
        bom_info.text = f"{Path(path).name}: sheet '{b.sheet}', {len(b.lines)} unique MPNs{extra}"

    async def run_bom() -> None:
        if not state["bom_path"]:
            ui.notify("Upload or pick a BOM first", type="warning")
            return
        src = chosen_sources()
        if not src:
            ui.notify("Select at least one source", type="warning")
            return
        if start_job("bom", _bom_work, path=state["bom_path"], boards=int(boards.value or 1), sources=src,
                     refresh=bool(refresh.value)):
            await tick()

    async def download() -> None:
        job = jobs.last.get("bom")
        if not job or not job.result:
            return
        out = job.result

        def build() -> tuple[bytes, str]:
            with tempfile.TemporaryDirectory() as d:
                p = Path(d) / f"{Path(out['bom'].path).stem}_pricing.xlsx"
                report.write_bom_xlsx(out["report"], out["res"], out["bom"], p)
                return p.read_bytes(), p.name

        data, name = await run.io_bound(build)
        ui.download.content(data, name)

    def open_bom_line(row: dict) -> None:
        job = jobs.last.get("bom")
        if not job or not job.result or "key" not in row:
            return
        best = {"seller": row.get("seller"), "dist_pn": row.get("dist_pn")} if row.get("seller") else None
        drawer.show(job.result["res"], row["key"], int(row.get("need") or 1), row.get("mpn", ""),
                    f"{row.get('manufacturer', '')}  ·  need {row.get('need')}  ·  {row.get('designators', '')}"
                    + (f"  ·  flags: {row['flags']}" if row.get("flags") else ""), best)

    def render_bom(job: Job) -> None:
        bom_warn.clear()
        if job.status == "error":
            ui.notify(f"BOM lookup failed: {job.error}", type="negative", multi_line=True)
            return
        rep, res = job.result["report"], job.result["res"]
        sm = rep["summary"]
        bom_grid.options["rowData"] = rep["lines"]
        bom_grid.update()
        dl_btn.enable()
        if not state["bom_path"]:
            state["bom_path"] = job.params["path"]
            if job.params["path"] in recent.options:
                recent.set_value(job.params["path"])
        bom_summary.clear()
        with bom_summary:
            ui.label(f"{Path(sm['bom']).name} × {sm['boards']} boards").classes("text-subtitle1")
            ui.badge(f"Total {sm['total_cost']:.2f} {sm['currency']}", color="primary").classes("text-body2")
            ui.badge(f"{sm['cost_per_board']:.2f} {sm['currency']} / board" if sm["cost_per_board"] is not None else "-",
                     color="primary").props("outline")
            ui.badge(f"{sm['priced']}/{sm['unique_parts']} priced",
                     color="positive" if sm["priced"] == sm["unique_parts"] else "warning")
            for flag, n in sorted(sm["flag_counts"].items(), key=lambda kv: -kv[1]):
                bad = re.search(BAD, flag)
                ui.badge(f"{flag}: {n}", color="negative" if bad else "orange").props("outline")
            if job.status == "cancelled":
                ui.badge("cancelled - partial data", color="grey")
            ui.label("API calls: " + (", ".join(f"{LABELS.get(k, k)} {v}" for k, v in sm["api_calls"].items()) or "none")
                     ).classes("text-caption text-grey-7")
        with bom_warn:
            if sm["lines_without_mpn"]:
                ui.label(f"Lines without MPN (not priced): {', '.join(sm['lines_without_mpn'])}") \
                    .classes("text-caption text-orange-9")
            for w in sm["warnings"]:
                ui.label(f"! {w}").classes("text-caption text-orange-9")

    # --- quick check handlers -------------------------------------------------
    async def run_quick() -> None:
        mpns = parse_mpns(mpn_text.value)
        if not mpns:
            ui.notify("Enter at least one part number", type="warning")
            return
        src = chosen_sources()
        if not src:
            ui.notify("Select at least one source", type="warning")
            return
        if start_job("quick", _quick_work, mpns=mpns, qty=int(q_qty.value or 1), sources=src,
                     refresh=bool(refresh.value)):
            await tick()

    def open_quick_line(row: dict) -> None:
        job = jobs.last.get("quick")
        if not job or not job.result or "key" not in row:
            return
        drawer.show(job.result["res"], row["key"], job.params["qty"], row.get("mpn", ""),
                    f"qty {job.params['qty']}  ·  {row.get('offers', 0)} offers", row.get("best"))

    def render_quick(job: Job) -> None:
        quick_warn.clear()
        if job.status == "error":
            ui.notify(f"Lookup failed: {job.error}", type="negative", multi_line=True)
            return
        qty, rows = job.params["qty"], []
        for r in job.result["rows"]:
            b = r["best"] or {}
            rows.append({
                "key": mpn_key(r["mpn"]), "mpn": r["mpn"], "qty": qty, "seller": b.get("seller"),
                "unit_price": b.get("unit_price"), "order_qty": b.get("order_qty"), "ext_price": b.get("ext_price"),
                "currency": b.get("currency"), "stock": b.get("stock"), "lead_weeks": b.get("lead_weeks"),
                "lifecycle": b.get("lifecycle"), "note": b.get("note"), "offers": len(r["offers"]),
                "status": ", ".join(f"{LABELS.get(k, k)}: {v}" for k, v in r["status"].items()),
                "best": {"seller": b.get("seller"), "dist_pn": b.get("dist_pn")} if b else None,
            })
        quick_grid.options["rowData"] = rows
        quick_grid.update()
        with quick_warn:
            res = job.result["res"]
            if job.status == "cancelled":
                ui.label("Cancelled - partial data").classes("text-caption text-grey-7")
            for w in res.warnings:
                ui.label(f"! {w}").classes("text-caption text-orange-9")
            ui.label("API calls: " + (", ".join(f"{LABELS.get(k, k)} {v}" for k, v in res.calls.items()) or "none")) \
                .classes("text-caption text-grey-7")

    # --- history handlers -----------------------------------------------------
    async def load_parts() -> None:
        parts = await run.io_bound(s.db.known_parts)
        h_part.set_options([p["key"] for p in parts], value=h_part.value)

    async def load_history() -> None:
        if not h_part.value:
            return
        mpn, days, qty = h_part.value, int(h_days.value or 90), int(h_qty.value or 1)
        rows = await run.io_bound(report.history, s.db, mpn, days, qty, s.settings.currency)
        series = []
        for src in sorted({r["source"] for r in rows}):
            pts = [r for r in rows if r["source"] == src]
            name = LABELS.get(src, src)
            series.append({"name": f"{name} price", "type": "line", "step": "end", "yAxisIndex": 0,
                           "connectNulls": False, "data": [[r["fetched_at"], r["unit_price"]] for r in pts]})
            series.append({"name": f"{name} stock", "type": "line", "yAxisIndex": 1, "symbol": "triangle",
                           "lineStyle": {"type": "dashed"}, "data": [[r["fetched_at"], r["stock"]] for r in pts]})
        chart.options["series"] = series
        chart.options["title"] = {"text": f"{mpn} at qty {qty}", "left": "center", "top": 22,
                                  "textStyle": {"fontSize": 13}}
        chart.update()
        h_table.rows = [{**r, "when": _local(r["fetched_at"])} for r in reversed(rows)]
        h_table.update()

    async def load_changes() -> None:
        parts = await run.io_bound(s.db.known_parts)
        alerts = await run.io_bound(report.changes, s.db, [p["key"] for p in parts], int(c_days.value or 0),
                                    1, s.settings.currency, float(c_thr.value or 0))
        c_table.rows = [{**a, "since": _local(a["since"]), "now": _local(a["now"]),
                         "changes": "; ".join(a["changes"])} for a in alerts]
        c_table.update()
        c_note.text = f"{len(alerts)} change(s) across {len(parts)} cached parts (qty 1)."

    # --- polling --------------------------------------------------------------
    last_quota = [0.0]

    async def tick() -> None:
        job = jobs.current
        running = bool(job and job.running)
        strip.set_visibility(running)
        for b in run_buttons:
            b.set_enabled(not running)
        if running:
            progress.value = job.fraction
            prog_label.text = (f"{'BOM' if job.kind == 'bom' else 'Quick check'}: {job.label()}"
                               + ("  (cancelling...)" if job.cancel_requested else ""))
            cancel_btn.set_enabled(not job.cancel_requested)
        changed = False
        for kind, render in (("bom", render_bom), ("quick", render_quick)):
            j = jobs.last.get(kind)
            if j and not j.running and state["rendered"].get(kind) != j.id:
                state["rendered"][kind] = j.id
                render(j)
                changed = True
        if changed:
            refresh_quota()
            last_quota[0] = time.time()
            await load_parts()
        if time.time() - last_quota[0] > 15:
            refresh_quota()
            last_quota[0] = time.time()

    refresh_quota()
    last_quota[0] = time.time()
    ui.timer(0.5, tick)
    await load_parts()
