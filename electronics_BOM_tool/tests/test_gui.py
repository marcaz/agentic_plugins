"""GUI plumbing that can be tested without a browser: job registry and local-only security."""
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient

from bomprice.gui.jobs import JobBusy, JobManager
from bomprice.gui.security import (ALLOWED_HOSTS, OriginCheckMiddleware, same_origin, socketio_origin_ok,
                                   storage_secret)


# --- job manager --------------------------------------------------------------------
def test_one_job_at_a_time_and_progress():
    jm = JobManager()
    job = jm.start("bom", boards=2)
    with pytest.raises(JobBusy):
        jm.start("quick")
    job.update(37, 84, "LM317")
    assert job.label() == "37/84 – LM317" and job.fraction == pytest.approx(37 / 84)
    jm.finish(job, {"ok": 1})
    assert job.status == "done" and not jm.busy()
    assert jm.start("quick").id == job.id + 1  # free again


def test_job_cancel_and_error():
    jm = JobManager()
    job = jm.start("quick")
    assert not job.should_cancel()
    job.cancel()
    assert job.should_cancel()
    jm.finish(job, "partial")
    assert job.status == "cancelled" and job.result == "partial"
    j2 = jm.start("bom")
    jm.finish(j2, error="boom")
    assert j2.status == "error" and jm.last["bom"] is j2 and jm.last["quick"] is job


# --- security -------------------------------------------------------------------------
@pytest.mark.parametrize("origin,host,ok", [
    ("http://127.0.0.1:8080", "127.0.0.1:8080", True),
    ("http://localhost:8080", "localhost:8080", True),
    ("http://[::1]:8080", "[::1]:8080", True),
    ("http://evil.example:8080", "evil.example:8080", False),  # DNS rebinding
    ("http://evil.example", "127.0.0.1:8080", False),
    ("http://127.0.0.1:9999", "127.0.0.1:8080", False),
    ("null", "127.0.0.1:8080", False),
    (None, "127.0.0.1:8080", False),
])
def test_same_origin(origin, host, ok):
    assert same_origin(origin, host) is ok
    assert socketio_origin_ok(origin, {"HTTP_HOST": host}) is ok


def _client():
    async def page(request):
        return PlainTextResponse("ok")

    async def ws(websocket):
        await websocket.accept()
        await websocket.send_text("hi")
        await websocket.close()

    app = Starlette(routes=[Route("/", page, methods=["GET", "POST"]), WebSocketRoute("/_nicegui_ws/socket.io/", ws)],
                    middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS),
                                Middleware(OriginCheckMiddleware)])
    return TestClient(app, base_url="http://127.0.0.1:8080")


def test_host_and_origin_checks():
    c = _client()
    assert c.get("/").status_code == 200
    assert c.get("/", headers={"host": "evil.example:8080"}).status_code == 400  # rebinding: wrong Host
    assert c.post("/", headers={"origin": "http://127.0.0.1:8080"}).status_code == 200
    assert c.post("/").status_code == 200  # no Origin: not a browser page on another site
    assert c.post("/", headers={"origin": "https://evil.example"}).status_code == 403
    assert c.get("/", headers={"origin": "https://evil.example"}).status_code == 200  # plain GET can't read it (no CORS)
    with c.websocket_connect("/_nicegui_ws/socket.io/", headers={"origin": "http://127.0.0.1:8080", "host": "127.0.0.1:8080"}) as w:
        assert w.receive_text() == "hi"
    from starlette.testclient import WebSocketDenialResponse
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)) as exc:
        with c.websocket_connect("/_nicegui_ws/socket.io/", headers={"origin": "https://evil.example", "host": "127.0.0.1:8080"}) as w:
            w.receive_text()
    if isinstance(exc.value, WebSocketDenialResponse):
        assert exc.value.status_code == 403


def test_storage_secret_generated_once(tmp_path, monkeypatch):
    monkeypatch.delenv("BOMPRICE_GUI_SECRET", raising=False)
    a = storage_secret(tmp_path)
    assert len(a) >= 32 and storage_secret(tmp_path) == a
    monkeypatch.setenv("BOMPRICE_GUI_SECRET", "from-env")
    assert storage_secret(tmp_path) == "from-env"
