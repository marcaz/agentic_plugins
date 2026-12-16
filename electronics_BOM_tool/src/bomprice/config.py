from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Settings that hold keys. An empty value in the environment (e.g. a plugin option the user left blank)
# must not hide the same key in a .env file, so empty ones are dropped before the .env files load.
_KEY_VARS = ("DIGIKEY_CLIENT_ID", "DIGIKEY_CLIENT_SECRET", "MOUSER_API_KEY", "NEXAR_CLIENT_ID", "NEXAR_CLIENT_SECRET")


def home_dir() -> Path:
    """Folder for the user's .env, the SQLite cache and uploads.

    BOMPRICE_HOME wins; a Claude Code plugin install uses its persistent plugin data folder, because the
    plugin's own folder is replaced on every update; a source checkout keeps everything in the checkout.
    """
    for var in ("BOMPRICE_HOME", "CLAUDE_PLUGIN_DATA"):
        v = (os.environ.get(var) or "").strip()
        if v and "${" not in v:  # an unexpanded placeholder is not a path
            return Path(v).expanduser()
    return PROJECT_ROOT


def _bool(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def _int(v: str | None, default: int) -> int:
    try:
        return int(v) if v not in (None, "") else default
    except ValueError:
        return default


def _float(v: str | None, default: float) -> float:
    try:
        return float(v) if v not in (None, "") else default
    except ValueError:
        return default


@dataclass
class Settings:
    digikey_client_id: str = ""
    digikey_client_secret: str = ""
    digikey_sandbox: bool = False
    digikey_site: str = "LT"
    digikey_budget: int = 900
    mouser_api_key: str = ""
    mouser_budget: int = 900
    nexar_client_id: str = ""
    nexar_client_secret: str = ""
    nexar_budget: int = 20
    nexar_country: str = "LT"
    nexar_authorized_only: bool = False
    currency: str = "EUR"
    max_age_hours: float = 24.0
    db_path: Path = PROJECT_ROOT / "data" / "bomprice.sqlite"
    throttle: bool = True  # tests switch this off

    def secrets(self) -> list[str]:
        return [s for s in (self.digikey_client_secret, self.mouser_api_key, self.nexar_client_secret) if s]


def load_settings() -> Settings:
    for var in _KEY_VARS:
        v = os.environ.get(var)
        if v is not None and (not v.strip() or "${" in v):
            del os.environ[var]
    home = home_dir()
    # load_dotenv never overrides, so the first source that sets a value wins:
    # the process environment, then <home>/.env, then the checkout's .env, then ./.env.
    load_dotenv(home / ".env")
    if home != PROJECT_ROOT:
        load_dotenv(PROJECT_ROOT / ".env")
    load_dotenv()  # a .env in the current directory, if any
    e = os.environ.get
    return Settings(
        digikey_client_id=e("DIGIKEY_CLIENT_ID", ""),
        digikey_client_secret=e("DIGIKEY_CLIENT_SECRET", ""),
        digikey_sandbox=_bool(e("DIGIKEY_SANDBOX")),
        digikey_site=e("DIGIKEY_SITE") or "LT",
        digikey_budget=_int(e("DIGIKEY_DAILY_BUDGET"), 900),
        mouser_api_key=e("MOUSER_API_KEY", ""),
        mouser_budget=_int(e("MOUSER_DAILY_BUDGET"), 900),
        nexar_client_id=e("NEXAR_CLIENT_ID", ""),
        nexar_client_secret=e("NEXAR_CLIENT_SECRET", ""),
        nexar_budget=_int(e("NEXAR_DAILY_BUDGET"), 20),
        nexar_country=e("NEXAR_COUNTRY") or "LT",
        nexar_authorized_only=_bool(e("NEXAR_AUTHORIZED_ONLY")),
        currency=(e("BOMPRICE_CURRENCY") or "EUR").upper(),
        max_age_hours=_float(e("BOMPRICE_MAX_AGE_HOURS"), 24.0),
        db_path=Path(e("BOMPRICE_DB") or home / "data" / "bomprice.sqlite"),
    )
