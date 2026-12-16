"""Mouser Search API v1: part-number search, up to 10 part numbers per call."""
from __future__ import annotations

import re
import time

from ..models import Offer, PriceBreak, mpn_key
from .base import AuthError, Provider, ProviderError, parse_lead_weeks, parse_price, to_int

URL = "https://api.mouser.com/api/v1/search/partnumber"


class Mouser(Provider):
    name = "mouser"
    batch_size = 10
    min_interval = 2.1  # ~30 calls/min

    @property
    def daily_budget(self) -> int:
        return self.settings.mouser_budget

    def configured(self) -> bool:
        return bool(self.settings.mouser_api_key)

    def fetch_batch(self, mpns):
        body = {"SearchByPartRequest": {"mouserPartNumber": "|".join(mpns), "partSearchOptions": "Exact"}}
        j = None
        problem = ""
        for attempt in range(3):  # Mouser's CDN intermittently returns 5xx, empty or HTML bodies
            if attempt:
                time.sleep(4 * attempt if self.settings.throttle else 0)
            r = self.request("POST", URL, params={"apiKey": self.settings.mouser_api_key}, json=body)
            if r.status_code in (401, 403):
                raise AuthError(f"mouser rejected the API key (HTTP {r.status_code})")
            if r.status_code >= 500:
                problem = f"HTTP {r.status_code}"
                continue
            self.check(r)
            try:
                j = r.json()
                break
            except ValueError:
                problem = f"non-JSON reply ({len(r.content)} bytes)"
        if j is None:
            raise ProviderError(f"mouser: {problem} after 3 attempts")
        results = j.get("SearchResults")
        errors = j.get("Errors") or []
        if errors and not results:
            msg = "; ".join(str(e.get("Message", e)) for e in errors)
            raise (AuthError if "key" in msg.lower() else ProviderError)("mouser: " + msg)
        out = self.empty(mpns)
        leftovers = []
        for part in (results or {}).get("Parts") or []:
            if not sellable(part):
                continue
            k = mpn_key(part.get("ManufacturerPartNumber", ""))
            if k in out:
                out[k].append(parse_part(part))
            else:
                leftovers.append((k, part))
        # Truncated MPN in the BOM: attach results whose MPN starts with a still-unmatched query.
        for k, part in leftovers:
            owners = [q for q in out if not out[q] and k.startswith(q)]
            if len(owners) == 1:
                out[owners[0]].append(parse_part(part))
        return out


def sellable(part: dict) -> bool:
    """Skip catalogue-only entries Mouser can't sell in this region (no Mouser PN, no prices)."""
    if (part.get("MouserPartNumber") or "N/A") == "N/A":
        return False
    restricted = "does not presently sell" in (part.get("RestrictionMessage") or "").lower()
    return not (restricted and not part.get("PriceBreaks"))


def incoming(part: dict) -> str:
    lots = [o for o in part.get("AvailabilityOnOrder") or [] if o.get("Quantity")]
    return ", ".join(f"{o['Quantity']} due {str(o.get('Date', ''))[:10]}" for o in lots[:2])


def parse_part(part: dict) -> Offer:
    currency = ""
    breaks = []
    for b in part.get("PriceBreaks") or []:
        currency = (b.get("Currency") or currency).upper()
        price = parse_price(b.get("Price"), currency)
        qty = to_int(b.get("Quantity"))
        if price is not None and qty:
            breaks.append(PriceBreak(qty, price))
    stock = to_int(part.get("AvailabilityInStock"))
    if stock is None:
        m = re.match(r"\s*([\d.,\s]+)\s+In Stock", part.get("Availability") or "", re.I)
        stock = to_int(m.group(1)) if m else 0
    return Offer(
        source="mouser",
        seller="Mouser",
        mpn=part.get("ManufacturerPartNumber", ""),
        manufacturer=part.get("Manufacturer", ""),
        dist_pn=part.get("MouserPartNumber", ""),
        stock=stock,
        lead_weeks=parse_lead_weeks(part.get("LeadTime")) or None,  # "0 Days" means unknown
        note="; ".join(x for x in (incoming(part), part.get("SuggestedReplacement") and
                                   f"replacement: {part['SuggestedReplacement']}") if x),
        moq=to_int(part.get("Min")) or 1,
        mult=to_int(part.get("Mult")) or 1,
        lifecycle=part.get("LifecycleStatus") or "",
        currency=currency,
        url=part.get("ProductDetailUrl", ""),
        description=part.get("Description", ""),
        breaks=breaks,
    )
