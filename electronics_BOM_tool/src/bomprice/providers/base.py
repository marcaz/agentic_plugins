from __future__ import annotations

import re
import time

import httpx

from ..config import Settings
from ..models import Offer, mpn_key


class ProviderError(Exception):
    pass


class AuthError(ProviderError):
    """Credentials rejected: stop using this provider for the rest of the run."""


class Provider:
    """One distributor/aggregator API. Subclasses implement configured() and fetch_batch()."""

    name = "base"
    batch_size = 1
    min_interval = 0.0  # seconds between requests (per-minute rate limits)
    cache_hours: float | None = None  # overrides the default freshness window
    opt_in = False  # only used when explicitly requested

    def __init__(self, settings: Settings, client: httpx.Client):
        self.settings = settings
        self.client = client
        self.calls = 0  # billable calls made by this instance
        self._last = 0.0

    @property
    def daily_budget(self) -> int:
        return 1000

    def configured(self) -> bool:
        raise NotImplementedError

    def estimate_calls(self, batch: list[str]) -> int:
        return 1 if self.batch_size > 1 else len(batch)

    def fetch_batch(self, mpns: list[str]) -> dict[str, list[Offer]]:
        """Return {mpn_key: offers}; an empty list means not found."""
        raise NotImplementedError

    # --- HTTP helpers ----------------------------------------------------
    def request(self, method: str, url: str, *, billable: bool = True, **kw) -> httpx.Response:
        if self.settings.throttle and self.min_interval:
            wait = self._last + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        for attempt in range(2):
            self._last = time.monotonic()
            if billable:
                self.calls += 1
            r = self.client.request(method, url, **kw)
            if r.status_code != 429 or attempt:
                return r
            delay = min(float(r.headers.get("Retry-After", "5") or 5), 60.0)
            if self.settings.throttle:
                time.sleep(delay)
        return r

    def check(self, r: httpx.Response) -> None:
        # Own message instead of raise_for_status(): that one echoes the URL, which can hold an API key.
        if r.status_code >= 400:
            raise ProviderError(f"{self.name} HTTP {r.status_code}: {r.text[:300]}")

    def empty(self, mpns: list[str]) -> dict[str, list[Offer]]:
        return {mpn_key(m): [] for m in mpns}


# --- parsing helpers shared by providers ----------------------------------
def to_int(v) -> int | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return int(v)
    digits = re.sub(r"[^\d]", "", str(v))
    return int(digits) if digits else None


def to_float(v) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def parse_price(text, currency: str = "") -> float | None:
    """Parse '€1,23', '1.234,56 €', '$1,234.56', '0,123 €'."""
    if isinstance(text, (int, float)):
        return float(text)
    s = re.sub(r"[^\d,.]", "", str(text or ""))
    if not s or not re.search(r"\d", s):
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        if s.count(",") > 1:
            s = s.replace(",", "")
        elif currency.upper() in ("USD", "GBP", "CAD", "AUD") and len(s.split(",")[-1]) == 3:
            s = s.replace(",", "")  # thousands separator
        else:
            s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def parse_lead_weeks(text) -> float | None:
    """'84 Days' -> 12.0, '16 Weeks' -> 16.0, '16' -> 16.0."""
    if text in (None, ""):
        return None
    if isinstance(text, (int, float)):
        return float(text)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(day|week|wk)?", str(text), re.I)
    if not m:
        return None
    n = float(m.group(1))
    unit = (m.group(2) or "week").lower()
    return round(n / 7, 1) if unit.startswith("day") else n
