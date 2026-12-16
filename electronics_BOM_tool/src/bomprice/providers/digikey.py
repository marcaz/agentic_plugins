"""DigiKey Product Information API v4, 2-legged OAuth (client credentials)."""
from __future__ import annotations

import time
from urllib.parse import quote

from ..models import Offer, PriceBreak, mpn_key
from .base import AuthError, Provider, ProviderError, parse_lead_weeks, to_int

PROD = "https://api.digikey.com"
SANDBOX = "https://sandbox-api.digikey.com"


class DigiKey(Provider):
    name = "digikey"
    batch_size = 1  # one productdetails call per part
    min_interval = 0.6  # DigiKey allows ~120 calls/min

    def __init__(self, settings, client):
        super().__init__(settings, client)
        self._token = ""
        self._expires = 0.0

    @property
    def daily_budget(self) -> int:
        return self.settings.digikey_budget

    @property
    def base(self) -> str:
        return SANDBOX if self.settings.digikey_sandbox else PROD

    def configured(self) -> bool:
        return bool(self.settings.digikey_client_id and self.settings.digikey_client_secret)

    def _auth(self, force: bool = False) -> None:
        if not force and self._token and time.time() < self._expires - 30:
            return
        r = self.client.post(f"{self.base}/v1/oauth2/token", data={
            "client_id": self.settings.digikey_client_id,
            "client_secret": self.settings.digikey_client_secret,
            "grant_type": "client_credentials",
        })
        if r.status_code >= 400:
            hint = ""
            if not self.settings.digikey_sandbox and "Invalid clientId" in r.text:
                hint = (" (these look like Sandbox app credentials or the app lacks Product Information V4:"
                        " create a Production app, or set DIGIKEY_SANDBOX=true for test data)")
            raise AuthError(f"digikey auth failed HTTP {r.status_code}{hint}")
        j = r.json()
        self._token = j["access_token"]
        self._expires = time.time() + int(j.get("expires_in", 599))

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self._token}",
            "X-DIGIKEY-Client-Id": self.settings.digikey_client_id,
            "X-DIGIKEY-Locale-Site": self.settings.digikey_site,
            "X-DIGIKEY-Locale-Language": "en",
            "X-DIGIKEY-Locale-Currency": self.settings.currency,
        }

    def _call(self, method: str, path: str, **kw):
        self._auth()
        r = self.request(method, self.base + path, headers=self._headers(), **kw)
        if r.status_code == 401:
            self._auth(force=True)
            r = self.request(method, self.base + path, headers=self._headers(), **kw)
        if r.status_code in (401, 403):
            raise AuthError(f"digikey HTTP {r.status_code}: credentials not authorized for Product Information V4"
                            " (enable that API on the app in developer.digikey.com)")
        return r

    def fetch_batch(self, mpns):
        return {mpn_key(m): self._fetch_one(m) for m in mpns}

    def _fetch_one(self, mpn: str) -> list[Offer]:
        r = self._call("GET", f"/products/v4/search/{quote(mpn, safe='')}/productdetails")
        if r.status_code != 404:
            self.check(r)
            j = r.json()
            p = j.get("Product")
            if p and mpn_key(p.get("ManufacturerProductNumber", "")) == mpn_key(mpn):
                return parse_product(p, self._currency(j))
        return self._keyword(mpn)

    def _keyword(self, mpn: str) -> list[Offer]:
        r = self._call("POST", "/products/v4/search/keyword", json={"Keywords": mpn, "Limit": 10, "Offset": 0})
        if r.status_code == 404:
            return []
        self.check(r)
        j = r.json()
        cands = (j.get("ExactMatches") or []) + (j.get("Products") or [])
        key = mpn_key(mpn)
        for p in cands:
            if mpn_key(p.get("ManufacturerProductNumber", "")) == key:
                return parse_product(p, self._currency(j))
        # Truncated MPN in the BOM (often a missing packaging letter, e.g. Murata ...K vs ...L reels):
        # take the best-stocked prefix match and name the others.
        pref = {mpn_key(p.get("ManufacturerProductNumber", "")): p for p in cands
                if mpn_key(p.get("ManufacturerProductNumber", "")).startswith(key)}
        if not pref:
            return []
        offers_by = {k: parse_product(p, self._currency(j)) for k, p in pref.items()}
        pick = max(offers_by, key=lambda k: sum(o.stock or 0 for o in offers_by[k]))
        others = [pref[k].get("ManufacturerProductNumber", k) for k in pref if k != pick]
        for o in offers_by[pick]:
            if others:
                o.note = "; ".join(x for x in (o.note, "also matches " + ", ".join(others)) if x)
        return offers_by[pick]

    def _currency(self, j: dict) -> str:
        return ((j.get("SearchLocaleUsed") or {}).get("Currency") or self.settings.currency).upper()


def parse_product(p: dict, currency: str) -> list[Offer]:
    common = dict(
        source="digikey",
        seller="DigiKey",
        mpn=p.get("ManufacturerProductNumber", ""),
        manufacturer=(p.get("Manufacturer") or {}).get("Name", ""),
        lead_weeks=parse_lead_weeks(p.get("ManufacturerLeadWeeks")),
        lifecycle=(p.get("ProductStatus") or {}).get("Status", ""),
        currency=currency,
        url=p.get("ProductUrl", ""),
        description=(p.get("Description") or {}).get("ProductDescription", ""),
    )
    offers = []
    for v in p.get("ProductVariations") or []:
        pkg = (v.get("PackageType") or {}).get("Name", "")
        if "digi-reel" in pkg.lower():
            continue  # custom reel with a reeling fee; cut tape covers the same need
        breaks = [PriceBreak(int(b["BreakQuantity"]), float(b["UnitPrice"]))
                  for b in v.get("StandardPricing") or [] if b.get("BreakQuantity")]
        offers.append(Offer(
            **common,
            dist_pn=v.get("DigiKeyProductNumber", ""),
            packaging=pkg,
            stock=to_int(v.get("QuantityAvailableforPackageType")),
            moq=to_int(v.get("MinimumOrderQuantity")) or 1,
            breaks=breaks,
        ))
    if not offers:
        unit = p.get("UnitPrice")
        offers.append(Offer(**common, stock=to_int(p.get("QuantityAvailable")),
                            breaks=[PriceBreak(1, float(unit))] if unit else []))
    return offers
