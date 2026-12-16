from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .models import Offer, PriceBreak

SCHEMA = """
CREATE TABLE IF NOT EXISTS fetches(
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    mpn_key TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    found INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_fetches ON fetches(source, mpn_key, fetched_at);
CREATE TABLE IF NOT EXISTS offers(
    id INTEGER PRIMARY KEY,
    fetch_id INTEGER NOT NULL REFERENCES fetches(id),
    seller TEXT, mpn TEXT, manufacturer TEXT, dist_pn TEXT, packaging TEXT,
    stock INTEGER, lead_weeks REAL, moq INTEGER, mult INTEGER,
    lifecycle TEXT, currency TEXT, url TEXT, description TEXT, note TEXT
);
CREATE INDEX IF NOT EXISTS ix_offers ON offers(fetch_id);
CREATE TABLE IF NOT EXISTS price_breaks(
    offer_id INTEGER NOT NULL REFERENCES offers(id),
    qty INTEGER NOT NULL,
    unit_price REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_breaks ON price_breaks(offer_id);
CREATE TABLE IF NOT EXISTS api_calls(
    source TEXT NOT NULL,
    day TEXT NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY(source, day)
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Fetch:
    source: str
    mpn_key: str
    fetched_at: datetime
    offers: list[Offer]


def _locked(fn):
    """Serialise access to the shared connection (the GUI calls in from worker threads)."""
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    wrapper.__name__, wrapper.__doc__ = fn.__name__, fn.__doc__
    return wrapper


class DB:
    """SQLite cache. One connection shared by all threads, guarded by a re-entrant lock; WAL mode so the
    CLI, MCP server and GUI processes can read while another one writes."""

    def __init__(self, path: Path | str):
        path = Path(path)
        memory = str(path) == ":memory:"
        if not memory:
            path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=15)
        self.conn.row_factory = sqlite3.Row
        if not memory:
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(offers)")}
        if "note" not in cols:  # databases created before the column existed
            self.conn.execute("ALTER TABLE offers ADD COLUMN note TEXT")

    def journal_mode(self) -> str:
        with self._lock:
            return self.conn.execute("PRAGMA journal_mode").fetchone()[0]

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # --- fetches -------------------------------------------------------
    @_locked
    def save_fetch(self, source: str, key: str, offers: list[Offer], at: datetime | None = None) -> int:
        at = at or utcnow()
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO fetches(source, mpn_key, fetched_at, found) VALUES (?,?,?,?)",
                (source, key, at.isoformat(), 1 if offers else 0),
            )
            fid = cur.lastrowid
            for o in offers:
                oc = self.conn.execute(
                    "INSERT INTO offers(fetch_id, seller, mpn, manufacturer, dist_pn, packaging, stock, lead_weeks,"
                    " moq, mult, lifecycle, currency, url, description, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (fid, o.seller, o.mpn, o.manufacturer, o.dist_pn, o.packaging, o.stock, o.lead_weeks,
                     o.moq, o.mult, o.lifecycle, o.currency, o.url, o.description, o.note),
                )
                self.conn.executemany(
                    "INSERT INTO price_breaks(offer_id, qty, unit_price) VALUES (?,?,?)",
                    [(oc.lastrowid, b.qty, b.unit_price) for b in o.breaks],
                )
        return fid

    @_locked
    def _load(self, row: sqlite3.Row) -> Fetch:
        at = datetime.fromisoformat(row["fetched_at"])
        offers = []
        for o in self.conn.execute("SELECT * FROM offers WHERE fetch_id=? ORDER BY id", (row["id"],)):
            breaks = [PriceBreak(b["qty"], b["unit_price"]) for b in
                      self.conn.execute("SELECT qty, unit_price FROM price_breaks WHERE offer_id=? ORDER BY qty", (o["id"],))]
            offers.append(Offer(
                source=row["source"], seller=o["seller"], mpn=o["mpn"], manufacturer=o["manufacturer"] or "",
                dist_pn=o["dist_pn"] or "", packaging=o["packaging"] or "", stock=o["stock"],
                lead_weeks=o["lead_weeks"], moq=o["moq"] or 1, mult=o["mult"] or 1, lifecycle=o["lifecycle"] or "",
                currency=o["currency"] or "", url=o["url"] or "", description=o["description"] or "",
                note=o["note"] or "", breaks=breaks, fetched_at=at,
            ))
        return Fetch(row["source"], row["mpn_key"], at, offers)

    @_locked
    def latest_fetch(self, source: str, key: str) -> Fetch | None:
        row = self.conn.execute(
            "SELECT * FROM fetches WHERE source=? AND mpn_key=? ORDER BY fetched_at DESC, id DESC LIMIT 1",
            (source, key),
        ).fetchone()
        return self._load(row) if row else None

    @_locked
    def history(self, key: str, since: datetime | None = None) -> list[Fetch]:
        sql = "SELECT * FROM fetches WHERE mpn_key=?"
        args: list = [key]
        if since:
            sql += " AND fetched_at >= ?"
            args.append(since.isoformat())
        sql += " ORDER BY fetched_at, id"
        return [self._load(r) for r in self.conn.execute(sql, args).fetchall()]

    @_locked
    def known_parts(self) -> list[dict]:
        """Every cached part key with its number of fetches and the last fetch time (ISO, UTC)."""
        rows = self.conn.execute(
            "SELECT mpn_key AS key, COUNT(*) AS n, MAX(fetched_at) AS last FROM fetches GROUP BY mpn_key ORDER BY mpn_key"
        ).fetchall()
        return [{"key": r["key"], "fetches": r["n"], "last": r["last"]} for r in rows]

    # --- API call accounting -------------------------------------------
    @staticmethod
    def _day(day: str | None) -> str:
        return day or utcnow().strftime("%Y-%m-%d")

    @_locked
    def add_calls(self, source: str, n: int, day: str | None = None) -> None:
        if n <= 0:
            return
        with self.conn:
            self.conn.execute(
                "INSERT INTO api_calls(source, day, count) VALUES (?,?,?) "
                "ON CONFLICT(source, day) DO UPDATE SET count = count + excluded.count",
                (source, self._day(day), n),
            )

    @_locked
    def calls_today(self, source: str, day: str | None = None) -> int:
        row = self.conn.execute("SELECT count FROM api_calls WHERE source=? AND day=?", (source, self._day(day))).fetchone()
        return row["count"] if row else 0
