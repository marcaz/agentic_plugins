"""Read Altium BOM exports (XLSX or CSV): find the header row, map columns, merge lines by MPN."""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path

from .models import mpn_key

# Normalised header names (lowercase, alphanumerics only), most specific first.
MPN_EXACT = ["manufacturerpartnumber1", "manufacturerpartnumber", "mfrpartnumber", "mfrpartno", "mfrpn",
             "manufacturerpn", "mfgpartnumber", "mfgpn", "mpn"]
MPN_CONTAINS = ["manufacturerpartnumber", "mfrpart", "mfgpart"]
QTY = ["quantity", "qty", "quantityperboard", "qtyperboard"]
DESIG = ["designator", "designators", "refdes", "reference", "references"]
MFR = ["manufacturer1", "manufacturer", "mfr", "mfg", "manufacturername"]
DESC = ["description", "comment"]
VALUE = ["value"]
INTERNAL = ["partnumber", "internalpartnumber", "ipn"]


def _norm(v) -> str:
    return re.sub(r"[^a-z0-9]", "", str(v or "").lower())


def clean_mpn(raw: str) -> str:
    """Drop packaging notes appended after the MPN, e.g. 'CS1005X7R103K500NR 7"REEL' -> first token."""
    s = str(raw or "").strip()
    if not s:
        return ""
    first = s.split()[0]
    return first.strip("\"'")


@dataclass
class BomLine:
    mpn: str  # cleaned MPN used for lookups
    raw_mpn: str
    manufacturer: str = ""
    qty: int = 0  # per board
    designators: list[str] = field(default_factory=list)
    description: str = ""
    value: str = ""
    internal_pn: str = ""
    rows: list[int] = field(default_factory=list)

    @property
    def key(self) -> str:
        return mpn_key(self.mpn)


@dataclass
class Bom:
    path: Path
    sheet: str
    lines: list[BomLine]  # merged, with an MPN
    no_mpn: list[BomLine]  # lines that cannot be priced
    columns: dict[str, str]


def _rows(path: Path):
    """Yield (sheet_name, rows) for each sheet / the CSV."""
    if path.suffix.lower() == ".csv":
        with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
            yield path.stem, [list(r) for r in csv.reader(f)]
        return
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            yield ws.title, [list(r) for r in ws.iter_rows(values_only=True)]
    finally:
        wb.close()


def _pick(headers: list[str], exact: list[str], contains: list[str] = ()) -> int | None:
    for alias in exact:
        if alias in headers:
            return headers.index(alias)
    for alias in contains:
        for i, h in enumerate(headers):
            if alias in h:
                return i
    return None


def _find_header(rows: list[list]) -> tuple[int, dict[str, int]] | None:
    for i, row in enumerate(rows[:40]):
        headers = [_norm(c) for c in row]
        mpn = _pick(headers, MPN_EXACT, MPN_CONTAINS)
        if mpn is None:
            continue
        cols = {"mpn": mpn}
        for name, aliases in (("qty", QTY), ("designator", DESIG), ("manufacturer", MFR),
                              ("description", DESC), ("value", VALUE), ("internal_pn", INTERNAL)):
            idx = _pick(headers, aliases)
            if idx is not None:
                cols[name] = idx
        return i, cols
    return None


def _cell(row: list, idx: int | None) -> str:
    if idx is None or idx >= len(row) or row[idx] is None:
        return ""
    v = row[idx]
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def read_bom(path: str | Path) -> Bom:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    for sheet, rows in _rows(path):
        found = _find_header(rows)
        if not found:
            continue
        hdr, cols = found
        header_row = rows[hdr]
        merged: dict[str, BomLine] = {}
        no_mpn: list[BomLine] = []
        for r_i, row in enumerate(rows[hdr + 1:], start=hdr + 2):
            if not any(c not in (None, "") for c in row):
                continue
            raw = _cell(row, cols["mpn"])
            desig = [d for d in re.split(r"[,\s;]+", _cell(row, cols.get("designator"))) if d]
            qty_text = _cell(row, cols.get("qty"))
            try:
                qty = int(float(qty_text)) if qty_text else len(desig)
            except ValueError:
                qty = len(desig)
            line = BomLine(
                mpn=clean_mpn(raw), raw_mpn=raw,
                manufacturer=_cell(row, cols.get("manufacturer")),
                qty=qty, designators=desig,
                description=_cell(row, cols.get("description")),
                value=_cell(row, cols.get("value")),
                internal_pn=_cell(row, cols.get("internal_pn")),
                rows=[r_i],
            )
            if not line.mpn:
                if line.designators or line.description:
                    no_mpn.append(line)
                continue
            if qty <= 0:
                continue
            if line.key in merged:
                m = merged[line.key]
                m.qty += line.qty
                m.designators += line.designators
                m.rows += line.rows
            else:
                merged[line.key] = line
        names = {k: str(header_row[i]) for k, i in cols.items()}
        return Bom(path, sheet, list(merged.values()), no_mpn, names)
    raise ValueError(f"{path.name}: no sheet has a 'Manufacturer Part Number' (or MPN) column header")
