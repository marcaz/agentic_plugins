"""Local-only hardening for the GUI server.

The app holds distributor API keys, so a random web page must not be able to drive it through the
browser (DNS rebinding, cross-site POSTs, cross-site websocket). Measures:

* bind to 127.0.0.1 (done in ``ui.run``);
* Host header must be 127.0.0.1 / localhost / [::1] (Starlette ``TrustedHostMiddleware``);
* websocket upgrades, Socket.IO traffic and unsafe HTTP methods with a foreign ``Origin`` get 403;
* Socket.IO's own CORS check is switched from NiceGUI's ``'*'`` to same-origin;
* the storage secret comes from the environment or a generated file next to the database.
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path
from urllib.parse import urlsplit

ALLOWED_HOSTS = ["127.0.0.1", "localhost", "[::1]"]
_LOCAL_NAMES = {"127.0.0.1", "localhost", "::1"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
SOCKET_PREFIX = "/_nicegui_ws"


def same_origin(origin: str | None, host: str | None) -> bool:
    """True if `origin` (e.g. 'http://127.0.0.1:8080') is this server as addressed by the Host header."""
    if not origin or not host or origin == "null":
        return False
    try:
        o = urlsplit(origin)
    except ValueError:
        return False
    return (o.scheme in ("http", "https") and (o.hostname or "") in _LOCAL_NAMES
            and o.netloc.lower() == host.lower())


class OriginCheckMiddleware:
    """Reject cross-origin websocket upgrades, Socket.IO requests and state-changing HTTP requests.

    Requests without an Origin header (curl, the CLI) are let through: they cannot come from a
    browser page on another site, and the Host check still applies to them.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            headers = {k.lower(): v for k, v in scope.get("headers", [])}
            origin = headers.get(b"origin")
            guarded = (scope["type"] == "websocket"
                       or scope.get("path", "").startswith(SOCKET_PREFIX)
                       or scope.get("method", "GET") not in SAFE_METHODS)
            if guarded and origin is not None and not same_origin(
                    origin.decode("latin-1"), headers.get(b"host", b"").decode("latin-1")):
                await _reject(scope, send)
                return
        await self.app(scope, receive, send)


async def _reject(scope, send) -> None:
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 1008})  # uvicorn answers the upgrade with 403
        return
    body = b"Forbidden: cross-origin request"
    await send({"type": "http.response.start", "status": 403,
                "headers": [(b"content-type", b"text/plain"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


def socketio_origin_ok(origin, environ=None) -> bool:
    """Callable for engine.io's ``cors_allowed_origins``: same-origin only."""
    host = (environ or {}).get("HTTP_HOST")
    return same_origin(origin, host)


def install(app) -> None:
    """Add the middlewares to NiceGUI's FastAPI app and tighten Socket.IO's CORS setting."""
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    from nicegui import core

    app.add_middleware(OriginCheckMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)  # outermost: runs first
    core.sio.eio.cors_allowed_origins = socketio_origin_ok


def storage_secret(data_dir: Path) -> str:
    """BOMPRICE_GUI_SECRET from the environment/.env, else a random secret generated once and kept in data/."""
    env = os.environ.get("BOMPRICE_GUI_SECRET", "").strip()
    if env:
        return env
    path = data_dir / ".gui_storage_secret"
    try:
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    except FileNotFoundError:
        pass
    value = secrets.token_urlsafe(32)
    data_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    return value
