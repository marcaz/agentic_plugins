"""bomprice GUI (NiceGUI). Launch with ``uv run bomprice-gui`` (browser) or ``uv run bomprice-gui --native``."""
from __future__ import annotations

import argparse
import os
from pathlib import Path

from ..config import load_settings

# Keep NiceGUI's per-browser storage next to the cache (data/ is git-ignored), not in the working directory.
# Must be set before nicegui is imported.
_DATA_DIR = Path(load_settings().db_path).parent
os.environ.setdefault("NICEGUI_STORAGE_PATH", str(_DATA_DIR / ".nicegui"))

from nicegui import app, ui  # noqa: E402

# Native-window settings live at import time, outside any __main__ guard: the pywebview window runs in a
# separate process that re-imports this module.
app.native.window_args["resizable"] = True
app.native.window_args["min_size"] = (1000, 650)

HOST = "127.0.0.1"


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="bomprice-gui", description="bomprice web GUI (local only)")
    ap.add_argument("--native", action="store_true", help="open in a desktop window (Edge WebView2) instead of a browser tab")
    ap.add_argument("--port", type=int, default=8080, help="browser mode port (default 8080; native picks a free port)")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = ap.parse_args(argv)

    import multiprocessing
    multiprocessing.freeze_support()

    from . import pages  # noqa: F401  (registers the page)
    from . import security

    security.install(app)
    ui.run(
        host=HOST,  # NiceGUI would bind 0.0.0.0 in browser mode
        port=None if args.native else args.port,
        title="bomprice",
        favicon="\U0001F4B6",
        native=args.native,
        window_size=(1400, 900) if args.native else None,
        reload=False,
        show=not args.no_browser,
        storage_secret=security.storage_secret(_DATA_DIR),
        show_welcome_message=True,
    )


if __name__ == "__main__":
    main()
