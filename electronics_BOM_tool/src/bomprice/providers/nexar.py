"""Nexar (Octopart) Supply GraphQL API. Opt-in: the free plan has a small matched-parts quota."""
from __future__ import annotations

import time

from ..models import Offer, PriceBreak, mpn_key
from .base import AuthError, Provider, ProviderError, to_int

TOKEN_URL = "https://identity.nexar.com/connect/token"
API_URL = "https://api.nexar.com/graphql"
UNAUTHORIZED = "unauthorized seller"

QUERY = """
query Match($queries: [SupPartMatchQuery!]!, $currency: String, $country: String, $authorizedOnly: Boolean) {
  supMultiMatch(queries: $queries, currency: $currency, country: $country) {
    reference
    parts {
      mpn
      manufacturer { name }
      shortDescription
      octopartUrl
      sellers(authorizedOnly: $authorizedOnly) {
        isAuthorized
        company { name }
        offers {
          sku
          inventoryLevel
          moq
          orderMultiple
          factoryLeadDays
          packaging
          clickUrl
          prices { quantity price currency convertedPrice convertedCurrency }
        }
      }
    }
  }
}
"""


class Nexar(Provider):
    name = "nexar"
    batch_size = 20
    cache_hours = 168.0  # a week: quota is precious
    opt_in = True

    def __init__(self, settings, client):
        super().__init__(settings, client)
        self._token = ""
        self._expires = 0.0

    @property
    def daily_budget(self) -> int:
        return self.settings.nexar_budget  # counted in matched parts

    def configured(self) -> bool:
        return bool(self.settings.nexar_client_id and self.settings.nexar_client_secret)

    def estimate_calls(self, batch):
        return len(batch)

    def _auth(self) -> None:
        if self._token and time.time() < self._expires - 60:
            return
        r = self.client.post(TOKEN_URL, data={
            "grant_type": "client_credentials",
            "client_id": self.settings.nexar_client_id,
            "client_secret": self.settings.nexar_client_secret,
        })
        if r.status_code >= 400:
            raise AuthError(f"nexar auth failed HTTP {r.status_code}: {r.text[:200]}")
        j = r.json()
        self._token = j["access_token"]
        self._expires = time.time() + int(j.get("expires_in", 3600))

    def fetch_batch(self, mpns):
        self._auth()
        variables = {
            "queries": [{"mpn": m, "reference": mpn_key(m), "limit": 1} for m in mpns],
            "currency": self.settings.currency,
            "country": self.settings.nexar_country,
            "authorizedOnly": self.settings.nexar_authorized_only,
        }
        r = self.request("POST", API_URL, headers={"Authorization": f"Bearer {self._token}"},
                         json={"query": QUERY, "variables": variables}, billable=False)
        self.check(r)
        j = r.json()
        if j.get("errors") and not j.get("data"):
            msg = "; ".join(e.get("message", "") for e in j["errors"])
            # Quota/plan errors won't clear up within this run: stop instead of retrying every batch.
            fatal = any(w in msg.lower() for w in ("part limit", "upgrade your plan", "not authorized"))
            raise (AuthError if fatal else ProviderError)("nexar: " + msg)
        out = self.empty(mpns)
        for match in (j.get("data") or {}).get("supMultiMatch") or []:
            key = match.get("reference")
            for part in match.get("parts") or []:
                self.calls += 1  # quota counts matched parts
                if key in out:
                    out[key].extend(parse_part(part, self.settings.currency))
        return out


def parse_part(part: dict, currency: str) -> list[Offer]:
    offers = []
    for seller in part.get("sellers") or []:
        name = (seller.get("company") or {}).get("name", "")
        unauthorized = seller.get("isAuthorized") is False
        for o in seller.get("offers") or []:
            prices = o.get("prices") or []
            native = [p for p in prices if (p.get("currency") or "").upper() == currency.upper()]
            if native:
                breaks = [PriceBreak(int(p["quantity"]), float(p["price"])) for p in native]
                cur = currency.upper()
            else:
                conv = [p for p in prices if p.get("convertedPrice") is not None]
                breaks = [PriceBreak(int(p["quantity"]), float(p["convertedPrice"])) for p in conv]
                cur = (conv[0].get("convertedCurrency") if conv else currency) or currency
            lead_days = o.get("factoryLeadDays")
            offers.append(Offer(
                source="nexar",
                seller=name,
                mpn=part.get("mpn", ""),
                manufacturer=(part.get("manufacturer") or {}).get("name", ""),
                dist_pn=o.get("sku") or "",
                packaging=o.get("packaging") or "",
                stock=to_int(o.get("inventoryLevel")),
                lead_weeks=round(lead_days / 7, 1) if lead_days else None,
                moq=to_int(o.get("moq")) or 1,
                mult=to_int(o.get("orderMultiple")) or 1,
                currency=cur.upper(),
                url=o.get("clickUrl") or part.get("octopartUrl") or "",
                description=part.get("shortDescription") or "",
                note=UNAUTHORIZED if unauthorized else "",
                breaks=[b for b in breaks if b.qty > 0],
            ))
    return offers
