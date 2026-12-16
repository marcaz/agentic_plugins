"""Turn lookups into price comparisons, BOM cost reports, history and change alerts."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from .bom import Bom
from .db import DB, Fetch, utcnow
from .models import Offer, best_offer, is_unauthorized, lifecycle_risk, mpn_key, prefer_authorized, prefer_manufacturer
from .service import LookupResult


def _sort_key(o: Offer, qty: int):
    p = o.price_for(qty)
    return (p is None, p[0] * p[1] if p else 0)


def part_comparison(res: LookupResult, qty: int, currency: str) -> list[dict]:
    """Per requested MPN: best offer plus every offer at the requested quantity."""
    out = []
    for key, name in res.names.items():
        offers = sorted(res.offers.get(key, []), key=lambda o: _sort_key(o, qty))
        best = best_offer(prefer_authorized(offers), qty, currency)
        out.append({
            "mpn": name,
            "status": res.status.get(key, {}),
            "best": best[0].to_dict(qty) if best else None,
            "offers": [o.to_dict(qty) for o in offers],
        })
    return out


def bom_report(bom: Bom, res: LookupResult, boards: int, currency: str) -> dict:
    lines = []
    total = 0.0
    flags_count: dict[str, int] = {}
    for line in bom.lines:
        need = line.qty * boards
        all_offers = res.offers.get(line.key, [])
        offers = prefer_manufacturer(all_offers, line.manufacturer)
        best = best_offer(prefer_authorized(offers), need, currency)
        flags = []
        if all_offers and offers is all_offers and line.manufacturer:
            flags.append("other manufacturer only")
        row = {
            "designators": ", ".join(line.designators),
            "mpn": line.raw_mpn,
            "manufacturer": line.manufacturer,
            "description": line.description,
            "qty_per_board": line.qty,
            "need": need,
        }
        if not offers:
            flags.append("not found")
        elif not best:
            flags.append("no price")
        if best:
            o, order_qty, unit = best
            ext = order_qty * unit
            total += ext if o.currency.upper() == currency.upper() else 0
            if o.currency.upper() != currency.upper():
                flags.append(f"priced in {o.currency}")
            if is_unauthorized(o):
                flags.append("broker only")
            if (o.stock or 0) < need:
                flags.append("low stock")
            if order_qty > need:
                flags.append(f"MOQ/break buys {order_qty}")
            if mpn_key(o.mpn) != line.key:
                flags.append(f"matched {o.mpn}")
            if line.mpn != line.raw_mpn:
                flags.append(f"searched as {line.mpn}")
            row.update({
                "seller": o.seller, "dist_pn": o.dist_pn, "packaging": o.packaging,
                "order_qty": order_qty, "unit_price": round(unit, 5), "ext_price": round(ext, 2),
                "currency": o.currency, "stock": o.stock, "lead_weeks": o.lead_weeks,
                "lifecycle": o.lifecycle, "note": o.note, "url": o.url,
            })
        if any(lifecycle_risk(o.lifecycle) for o in offers):
            flags.append("lifecycle risk")
        sellers_with_stock = {o.seller for o in offers if (o.stock or 0) >= need and not is_unauthorized(o)}
        if offers and len(sellers_with_stock) <= 1:
            flags.append("single source" if sellers_with_stock else "no seller has full qty")
        for f in flags:
            kind = f.split(" ")[0] if f.startswith(("matched", "searched", "MOQ", "priced")) else f
            flags_count[kind] = flags_count.get(kind, 0) + 1
        row["flags"] = "; ".join(flags)
        lines.append(row)
    summary = {
        "bom": str(bom.path),
        "sheet": bom.sheet,
        "boards": boards,
        "currency": currency,
        "unique_parts": len(bom.lines),
        "priced": sum(1 for r in lines if "unit_price" in r),
        "total_cost": round(total, 2),
        "cost_per_board": round(total / boards, 2) if boards else None,
        "lines_without_mpn": [", ".join(l.designators) or l.description for l in bom.no_mpn],
        "flag_counts": flags_count,
        "sources": res.sources,
        "api_calls": res.calls,
        "warnings": res.warnings,
    }
    return {"summary": summary, "lines": lines}


def write_bom_xlsx(report: dict, res: LookupResult, bom: Bom, out: Path) -> Path:
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "BOM pricing"
    cols = ["designators", "mpn", "manufacturer", "qty_per_board", "need", "seller", "dist_pn", "packaging",
            "order_qty", "unit_price", "ext_price", "currency", "stock", "lead_weeks", "lifecycle", "note", "flags",
            "description", "url"]
    ws.append(cols)
    warn = PatternFill("solid", fgColor="FFF2CC")
    bad = PatternFill("solid", fgColor="F8CBAD")
    for r in report["lines"]:
        ws.append([r.get(c) for c in cols])
        f = r.get("flags", "")
        if f:
            fill = bad if ("not found" in f or "no price" in f or "lifecycle" in f or "no seller" in f) else warn
            for cell in ws[ws.max_row]:
                cell.fill = fill
    for c in ws[1]:
        c.font = Font(bold=True)
    ws.freeze_panes = "A2"
    s = report["summary"]
    ws.append([])
    ws.append(["TOTAL", None, None, None, None, None, None, None, None, None, s["total_cost"], s["currency"]])
    ws[ws.max_row][0].font = Font(bold=True)
    widths = {"designators": 22, "mpn": 24, "manufacturer": 18, "description": 40, "flags": 40, "url": 30, "dist_pn": 22}
    for i, c in enumerate(cols, 1):
        ws.column_dimensions[get_column_letter(i)].width = widths.get(c, 11)

    alt = wb.create_sheet("All offers")
    alt.append(["mpn", "seller", "manufacturer", "dist_pn", "packaging", "stock", "moq", "lead_weeks", "lifecycle",
                "note", "currency", "price_breaks", "fetched_at"])
    for line in bom.lines:
        for o in res.offers.get(line.key, []):
            d = o.to_dict()
            alt.append([line.raw_mpn, d["seller"], d["manufacturer"], d["dist_pn"], d["packaging"], d["stock"],
                        d["moq"], d["lead_weeks"], d["lifecycle"], d["note"], d["currency"],
                        "  ".join(f"{q}: {p}" for q, p in d["price_breaks"]), d["fetched_at"]])
    for c in alt[1]:
        c.font = Font(bold=True)

    info = wb.create_sheet("Summary")
    for k, v in s.items():
        info.append([k, str(v) if isinstance(v, (list, dict)) else v])
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return out


# --- history and change detection -----------------------------------------
def _snapshot(f: Fetch, qty: int, currency: str) -> dict:
    best = best_offer(f.offers, qty, currency)
    return {
        "source": f.source,
        "fetched_at": f.fetched_at.isoformat(timespec="minutes"),
        "found": bool(f.offers),
        "best_seller": best[0].seller if best else None,
        "unit_price": round(best[2], 5) if best else None,
        "currency": best[0].currency if best else None,
        "stock": max((o.stock or 0 for o in f.offers), default=None),
        "lead_weeks": next((o.lead_weeks for o in f.offers if o.lead_weeks), None),
        "lifecycle": next((o.lifecycle for o in f.offers if o.lifecycle), ""),
    }


def history(db: DB, mpn: str, days: int, qty: int, currency: str) -> list[dict]:
    since = utcnow() - timedelta(days=days)
    return [_snapshot(f, qty, currency) for f in db.history(mpn_key(mpn), since)]


def changes(db: DB, mpns: list[str], days: int, qty: int, currency: str, threshold_pct: float) -> list[dict]:
    """Compare each part's latest fetch with the latest fetch at least `days` older (else the oldest)."""
    alerts = []
    for mpn in mpns:
        by_source: dict[str, list[Fetch]] = {}
        for f in db.history(mpn_key(mpn)):
            by_source.setdefault(f.source, []).append(f)
        for source, fetches in by_source.items():
            if len(fetches) < 2:
                continue
            new = fetches[-1]
            cutoff = new.fetched_at - timedelta(days=days)
            older = [f for f in fetches[:-1] if f.fetched_at <= cutoff]
            base = older[-1] if older else fetches[0]
            a, b = _snapshot(base, qty, currency), _snapshot(new, qty, currency)
            msgs = []
            if a["unit_price"] and b["unit_price"] and a["currency"] == b["currency"]:
                pct = (b["unit_price"] - a["unit_price"]) / a["unit_price"] * 100
                if abs(pct) >= threshold_pct:
                    msgs.append(f"price {a['unit_price']} -> {b['unit_price']} {b['currency']} ({pct:+.0f}%)")
            if a["found"] and not b["found"]:
                msgs.append("no longer listed")
            if (a["stock"] or 0) > 0 and (b["stock"] or 0) == 0:
                msgs.append(f"stock {a['stock']} -> 0")
            elif a["stock"] and b["stock"] is not None and b["stock"] < a["stock"] * 0.5:
                msgs.append(f"stock {a['stock']} -> {b['stock']}")
            if a["lead_weeks"] and b["lead_weeks"] and b["lead_weeks"] - a["lead_weeks"] >= 4:
                msgs.append(f"lead time {a['lead_weeks']} -> {b['lead_weeks']} weeks")
            if b["lifecycle"] != a["lifecycle"] and b["lifecycle"]:
                msgs.append(f"lifecycle '{a['lifecycle']}' -> '{b['lifecycle']}'")
            if msgs:
                alerts.append({"mpn": mpn, "source": source, "since": a["fetched_at"], "now": b["fetched_at"],
                               "changes": msgs})
    return alerts
