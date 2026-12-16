from __future__ import annotations

import httpx

from ..config import Settings
from .base import Provider, ProviderError
from .digikey import DigiKey
from .mouser import Mouser
from .nexar import Nexar

ALL = (DigiKey, Mouser, Nexar)


def build_providers(settings: Settings, client: httpx.Client | None = None) -> list[Provider]:
    client = client or httpx.Client(timeout=30)
    return [cls(settings, client) for cls in ALL]


__all__ = ["Provider", "ProviderError", "DigiKey", "Mouser", "Nexar", "build_providers"]
