"""Cache-first lookup across providers, with a per-provider daily call budget."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable
from datetime import timedelta

import httpx

from .config import Settings, load_settings
from .db import DB, utcnow
from .models import Offer, mpn_key
from .providers import Provider, build_providers
from .providers.base import AuthError


@dataclass
class LookupResult:
    names: dict[str, str]  # key -> MPN as asked
    offers: dict[str, list[Offer]] = field(default_factory=dict)
    status: dict[str, dict[str, str]] = field(default_factory=dict)  # key -> source -> fresh/cached/stale/missing
    warnings: list[str] = field(default_factory=list)
    calls: dict[str, int] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)
    cancelled: bool = False


ProgressFn = Callable[[int, int, str], None]  # (done, total, current MPN)
CancelFn = Callable[[], bool]  # True = stop before the next distributor request


def chunks(items: list, n: int):
    for i in range(0, len(items), max(n, 1)):
        yield items[i:i + n]


class PriceService:
    def __init__(self, settings: Settings | None = None, db: DB | None = None,
                 providers: list[Provider] | None = None, client: httpx.Client | None = None):
        self.settings = settings or load_settings()
        self.db = db or DB(self.settings.db_path)
        self.providers = providers if providers is not None else build_providers(self.settings, client)

    def provider(self, name: str) -> Provider | None:
        return next((p for p in self.providers if p.name == name), None)

    def default_sources(self) -> list[str]:
        return [p.name for p in self.providers if p.configured() and not p.opt_in]

    def _redact(self, text: str) -> str:
        for s in self.settings.secrets():
            text = text.replace(s, "***")
        return text

    def lookup(self, mpns: list[str], sources: list[str] | None = None, refresh: bool = False,
               max_age_hours: float | None = None, on_progress: ProgressFn | None = None,
               cancel: CancelFn | None = None) -> LookupResult:
        """Cache-first lookup.

        on_progress(done, total, mpn) is called after every part (total = parts x sources); it runs on the
        calling thread and must only record plain values. cancel() is checked before each distributor
        request; once it returns True no more API calls are made and the rest is filled from old data.
        """
        names: dict[str, str] = {}
        for m in mpns:
            if str(m).strip():
                names.setdefault(mpn_key(m), str(m).strip())
        res = LookupResult(names=names, offers={k: [] for k in names}, status={k: {} for k in names})
        wanted = [s.lower() for s in sources] if sources else self.default_sources()
        if not wanted:
            res.warnings.append("No distributor API is configured. Fill in .env (see .env.example).")
        now = utcnow()
        active = [n for n in wanted if (p := self.provider(n)) is not None and p.configured()]
        total, done = len(names) * len(active), 0

        def tick(key: str) -> None:
            nonlocal done
            done += 1
            if on_progress:
                on_progress(done, total, names[key])

        if on_progress:
            on_progress(0, total, "")

        for name in wanted:
            p = self.provider(name)
            if p is None:
                res.warnings.append(f"Unknown source '{name}'. Known: {', '.join(x.name for x in self.providers)}")
                continue
            if not p.configured():
                res.warnings.append(f"{name}: no credentials in .env, skipped")
                continue
            res.sources.append(name)
            age = timedelta(hours=max_age_hours if max_age_hours is not None
                            else (p.cache_hours or self.settings.max_age_hours))
            todo, stale = [], {}
            for k in names:
                last = self.db.latest_fetch(name, k)
                if last and not refresh and now - last.fetched_at < age:
                    res.offers[k] += last.offers
                    res.status[k][name] = "cached" if last.offers else "missing"
                    tick(k)
                else:
                    todo.append(k)
                    if last:
                        stale[k] = last

            calls_before = p.calls
            budget_hit = False
            for batch in chunks(todo, p.batch_size):
                if not res.cancelled and cancel and cancel():
                    res.cancelled = True
                    res.warnings.append("Cancelled: remaining parts use old data where available")
                if res.cancelled:
                    self._use_stale(res, name, batch, stale, missing="cancelled")
                    for k in batch:
                        tick(k)
                    continue
                used = self.db.calls_today(name)
                if budget_hit or used + p.estimate_calls(batch) > p.daily_budget:
                    if not budget_hit:
                        res.warnings.append(f"{name}: daily budget reached ({used}/{p.daily_budget}); using old data")
                    budget_hit = True
                    self._use_stale(res, name, batch, stale)
                    for k in batch:
                        tick(k)
                    continue
                before = p.calls
                try:
                    got = p.fetch_batch([names[k] for k in batch])
                except AuthError as e:  # no point trying the remaining parts
                    res.warnings.append(self._redact(f"{name}: {e}"))
                    budget_hit = True
                    self._use_stale(res, name, batch, stale)
                    for k in batch:
                        tick(k)
                    continue
                except Exception as e:  # network, auth or API error: keep going with old data
                    res.warnings.append(self._redact(f"{name}: {type(e).__name__}: {e}"))
                    self._use_stale(res, name, batch, stale)
                    for k in batch:
                        tick(k)
                    continue
                finally:
                    self.db.add_calls(name, p.calls - before)
                for k in batch:
                    offers = got.get(k, [])
                    self.db.save_fetch(name, k, offers, now)
                    for o in offers:
                        o.fetched_at = now
                    res.offers[k] += offers
                    res.status[k][name] = "fresh" if offers else "missing"
                    tick(k)
            res.calls[name] = p.calls - calls_before
        return res

    @staticmethod
    def _use_stale(res: LookupResult, name: str, batch: list[str], stale: dict, missing: str = "error") -> None:
        for k in batch:
            if k in stale:
                res.offers[k] += stale[k].offers
                res.status[k][name] = "stale"
            else:
                res.status[k][name] = missing

    def usage(self) -> list[dict]:
        return [{
            "source": p.name,
            "configured": p.configured(),
            "opt_in": p.opt_in,
            "used_today": self.db.calls_today(p.name),
            "daily_budget": p.daily_budget,
        } for p in self.providers]
