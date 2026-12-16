from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime


def mpn_key(mpn: str) -> str:
    """Normalised part number used for caching and matching."""
    return "".join(str(mpn).split()).upper()


@dataclass
class PriceBreak:
    qty: int
    unit_price: float


@dataclass
class Offer:
    source: str  # provider that returned it: digikey / mouser / nexar
    seller: str  # distributor selling it (for Nexar: the actual seller)
    mpn: str
    manufacturer: str = ""
    dist_pn: str = ""
    packaging: str = ""
    stock: int | None = None
    lead_weeks: float | None = None
    moq: int = 1
    mult: int = 1
    lifecycle: str = ""
    currency: str = ""
    url: str = ""
    description: str = ""
    note: str = ""  # e.g. incoming stock "10616 due 2026-12-21"
    breaks: list[PriceBreak] = field(default_factory=list)
    fetched_at: datetime | None = None

    def price_for(self, qty: int) -> tuple[int, float] | None:
        """(order quantity, unit price) for buying at least `qty`, honouring MOQ, multiple and breaks."""
        breaks = sorted((b for b in self.breaks if b.qty > 0), key=lambda b: b.qty)
        if not breaks:
            return None
        order = max(int(qty), self.moq or 1, breaks[0].qty)
        mult = self.mult or 1
        if order % mult:
            order += mult - order % mult
        unit = breaks[0].unit_price
        for b in breaks:
            if b.qty <= order:
                unit = b.unit_price
        return order, unit

    def to_dict(self, qty: int | None = None) -> dict:
        d = {
            "seller": self.seller,
            "source": self.source,
            "mpn": self.mpn,
            "manufacturer": self.manufacturer,
            "dist_pn": self.dist_pn,
            "packaging": self.packaging,
            "stock": self.stock,
            "lead_weeks": self.lead_weeks,
            "moq": self.moq,
            "lifecycle": self.lifecycle,
            "currency": self.currency,
            "note": self.note,
            "price_breaks": [[b.qty, b.unit_price] for b in sorted(self.breaks, key=lambda b: b.qty)],
            "url": self.url,
            "fetched_at": self.fetched_at.isoformat(timespec="minutes") if self.fetched_at else None,
        }
        if qty is not None:
            p = self.price_for(qty)
            if p:
                d["order_qty"], d["unit_price"] = p
                d["ext_price"] = round(p[0] * p[1], 4)
        return d


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def same_manufacturer(a: str, b: str) -> bool:
    """Loose match: 'ST Microelectronics' ~ 'STMicroelectronics', 'Murata Electronics' ~ 'Murata'."""
    x, y = _squash(a), _squash(b)
    if not x or not y:
        return False
    n = min(5, len(x), len(y))
    if x.startswith(y[:n]) or y.startswith(x[:n]):
        return True
    # 'NXP USA Inc.' ~ 'NXP Semiconductors', 'Bourns Inc.' ~ 'Bourns'
    wa, wb = re.findall(r"[a-z0-9]+", a.lower()), re.findall(r"[a-z0-9]+", b.lower())
    return bool(wa and wb and len(wa[0]) >= 3 and wa[0] == wb[0])


def prefer_manufacturer(offers: list[Offer], manufacturer: str) -> list[Offer]:
    """Offers from the BOM's manufacturer if there are any; otherwise all offers."""
    if not manufacturer:
        return offers
    return [o for o in offers if same_manufacturer(o.manufacturer, manufacturer)] or offers


def is_unauthorized(o: Offer) -> bool:
    return "unauthorized seller" in (o.note or "")


def prefer_authorized(offers: list[Offer]) -> list[Offer]:
    """Authorized-distributor offers if any exist; brokers only as a last resort."""
    return [o for o in offers if not is_unauthorized(o)] or offers


def best_offer(offers: list[Offer], qty: int, currency: str) -> tuple[Offer, int, float] | None:
    """Cheapest total for `qty`, preferring the target currency and offers with enough stock."""
    cands = [(o, *p) for o in offers if (p := o.price_for(qty))]
    if not cands:
        return None
    same_cur = [c for c in cands if c[0].currency.upper() == currency.upper()] or cands
    in_stock = [c for c in same_cur if (c[0].stock or 0) >= qty]
    pool = in_stock or same_cur
    return min(pool, key=lambda c: c[1] * c[2])


_BAD_LIFECYCLE = re.compile(r"obsolete|discontinu|nrnd|not recommended|end of life|eol|last time", re.I)


def lifecycle_risk(status: str) -> bool:
    return bool(status and _BAD_LIFECYCLE.search(status))
