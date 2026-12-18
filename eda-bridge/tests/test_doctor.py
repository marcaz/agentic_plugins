"""doctor: live context, connect-time handshake, read readiness, edit types, write auth and save state."""
import contextlib
import io
import json
import os
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import Mock, patch

import automation
import eda_client as cli
import projects
import server
import workflow as w
from version import VERSION

SECRET = "synthetic-token-7f3a"
EDITS = {k: True for k in ("text.modify", "pin.noConnect", "wire.create", "wire.modify", "wire.delete",
                           "component.modify")}


def ctx(project="B", page="page-new", session="s1", tab="tab-new", kind=1):
    return dict(project=project, pcb=page, type=kind, tab=tab, session=session)


def live(context):
    doc = dict(uuid=context["pcb"], documentType=context["type"], parentProjectUuid=context["project"],
               tabId=context["tab"])
    return dict(context=context, doc=doc, protocol=2, extension=VERSION, editor="synthetic",
                schematicNetlist=True, schematicEdits=True, sheetEdits=dict(EDITS))


def status(hello_context):
    at = time.time() - 30
    return dict(connected=True, server=VERSION, protocol=2, connected_at=at,
                hello=dict(kind="hello", version=VERSION, info=dict(context=hello_context, extension=VERSION, protocol=2)),
                helloContext=dict(source="connect-time", connectedAt=at, ageSeconds=30.0))


def http_for(st, accepted=True):
    def http(path, body=None, timeout=90):
        if path == "/status":
            return st
        if path == "/auth":
            if accepted is None:
                raise SystemExit("bridge server not reachable (Not Found)")
            return {"accepted": accepted}
        raise AssertionError(path)
    return http


class Doctor(unittest.TestCase):
    def test_read_readiness_edit_types_and_auth_are_separate(self):
        c = ctx()
        with patch.dict(os.environ, FC_BRIDGE_TOKEN=SECRET):
            report = w.doctor(http_for(status(c), accepted=False), Mock(return_value=live(c)))
        self.assertEqual(report["state"], "schematic_ready")
        self.assertEqual(report["readiness"], {"read": "ready", "document": "schematic"})
        self.assertEqual(report["writeAuth"], {"tokenPresent": True, "serverAccepts": False, "writesEnabled": False})
        self.assertTrue(report["editTypes"]["schematic"]["text-replace"])
        self.assertTrue(report["editTypes"]["schematic"]["nc-wire"])
        with patch.dict(os.environ, FC_BRIDGE_TOKEN=""):
            report = w.doctor(http_for(status(c), accepted=False), Mock(return_value=live(c)))
        self.assertEqual(report["writeAuth"]["tokenPresent"], False)
        self.assertEqual(report["readiness"]["read"], "ready")
        older = dict(live(c), extension="0.9.0")
        report = w.doctor(http_for(status(c)), Mock(return_value=older))
        self.assertFalse(report["editTypes"]["schematic"]["text-replace"])
        self.assertTrue(report["editTypes"]["schematic"]["place"])

    def test_token_never_printed(self):
        c = ctx()
        out = io.StringIO()
        with (patch.dict(os.environ, FC_BRIDGE_TOKEN=SECRET), patch.object(cli, "_http", http_for(status(c))),
              patch.object(cli, "rpc", Mock(return_value=live(c))), contextlib.redirect_stdout(out)):
            cli.main(["doctor", "--expect-project", "B"])
        self.assertNotIn(SECRET, out.getvalue())
        self.assertIn('"tokenPresent": true', out.getvalue())
        # The real server answers /auth with a boolean only.
        with (server.ThreadingHTTPServer(("127.0.0.1", 0), server.Http) as http,
              patch.object(server, "HTTP_PORT", http.server_port),
              patch.object(cli, "HTTP", f"http://127.0.0.1:{http.server_port}")):
            threading.Thread(target=http.serve_forever, daemon=True).start()
            try:
                with patch.dict(os.environ, FC_BRIDGE_TOKEN=SECRET):
                    reply = cli._http("/auth", {})
                    self.assertEqual(reply, {"accepted": True})
                    self.assertNotIn(SECRET, repr(reply))
                    wrong = urllib.request.Request(cli.HTTP + "/auth", data=b"{}", headers={
                        "Content-Type": "application/json", "Authorization": "Bearer other"})
                    with urllib.request.urlopen(wrong, timeout=10) as r:
                        self.assertEqual(json.loads(r.read()), {"accepted": False})
                with patch.dict(os.environ, FC_BRIDGE_TOKEN=""):
                    self.assertEqual(cli._http("/auth", {}), {"accepted": False})
            finally:
                http.shutdown()

    def test_auth_unknown_on_old_server(self):
        c = ctx()
        with patch.dict(os.environ, FC_BRIDGE_TOKEN=SECRET):
            report = w.doctor(http_for(status(c), accepted=None), Mock(return_value=live(c)))
        self.assertEqual(report["writeAuth"], {"tokenPresent": True, "serverAccepts": "unknown",
                                               "writesEnabled": False})
        error = urllib.error.HTTPError("http://127.0.0.1/auth", 404, "Not Found", {}, None)
        with patch.object(cli.urllib.request, "urlopen", side_effect=error):
            self.assertEqual(w._write_auth(cli._http)["serverAccepts"], "unknown")

    def test_unsaved_null_reported_unknown(self):
        c = ctx()
        report = w.doctor(http_for(status(c)), Mock(return_value=live(c)))
        self.assertEqual(report["saveState"]["durable"], "unknown")
        self.assertEqual(report["saveState"]["documents"], [{"uuid": "page-new", "type": 1, "unsaved": "unknown"}])
        info = dict(context=c, doc=live(c)["doc"])
        shot = dict(expected=c, project="B", session="s1", pages=[dict(id="page-new", schematic="a")],
                    coverage="complete", rules=[dict(schematic="a", tree=[])], errors=[])
        captured = automation.capture(Mock(side_effect=[info, shot, info]))
        self.assertIsNone(captured["unsaved"])
        self.assertEqual(captured["saveState"]["documents"][0]["unsaved"], "unknown")
        self.assertEqual(captured["saveState"]["durable"], "unknown")
        self.assertIn("saveState", projects.VOLATILE)

    def test_live_context_not_handshake(self):
        old, new = ctx(page="page-old", tab="tab-old"), ctx()
        report = w.doctor(http_for(status(old)), Mock(return_value=live(new)))
        self.assertEqual(report["context"]["source"], "live")
        self.assertEqual(report["context"]["page"], "page-new")
        self.assertNotIn("pcb", report["context"])
        self.assertEqual(report["handshake"]["source"], "connect-time")
        self.assertEqual(report["handshake"]["context"]["pcb"], "page-old")
        self.assertFalse(report["handshake"]["contextIsCurrent"])
        self.assertGreaterEqual(report["handshake"]["ageSeconds"], 0)
        same = w.doctor(http_for(status(new)), Mock(return_value=live(new)))
        self.assertTrue(same["handshake"]["contextIsCurrent"])
        board = ctx(page="board", kind=3)
        pcb = w.doctor(http_for(status(board)), Mock(return_value=live(board)))
        self.assertEqual(pcb["context"]["pcb"], "board")
        self.assertEqual(pcb["readiness"]["document"], "pcb")

    def test_wrong_project(self):
        c = ctx(project="B")
        report = w.doctor(http_for(status(c)), Mock(return_value=live(c)), expect_project="X")
        self.assertEqual(report["state"], "wrong_project")
        self.assertEqual(report["project"], {"expected": "X", "matches": False})
        self.assertEqual(report["readiness"]["read"], "not_ready")

    def test_stale_handshake_project_vs_live_project(self):
        hello, now = ctx(project="A", page="a-page"), ctx(project="B")
        report = w.doctor(http_for(status(hello)), Mock(return_value=live(now)), expect_project="B")
        self.assertNotEqual(report["state"], "wrong_project")
        self.assertEqual(report["state"], "schematic_ready")
        self.assertTrue(report["project"]["matches"])
        self.assertFalse(report["handshake"]["contextIsCurrent"])
        report = w.doctor(http_for(status(hello)), Mock(return_value=live(now)), expect_project="A")
        self.assertEqual(report["state"], "wrong_project")
        self.assertFalse(report["project"]["matches"])

    def test_failed_live_read_project_match_null(self):
        report = w.doctor(http_for(status(ctx(project="B"))), Mock(side_effect=SystemExit("info failed")),
                          expect_project="B")
        self.assertEqual(report["state"], "editor_unresponsive")
        self.assertIsNone(report["project"]["matches"])
        self.assertEqual(report["readiness"]["read"], "not_ready")
        self.assertNotIn("context", report)

    def test_status_labels_hello_connect_time(self):
        bridge = server.Bridge()
        self.assertIsNone(bridge.status()["helloContext"]["ageSeconds"])
        sock = Mock()
        bridge.attach(sock)
        hello = dict(kind="hello", version=VERSION, info=dict(context=ctx()))
        bridge.on_message(hello, sock)
        st = bridge.status()
        self.assertEqual(st["hello"], hello)
        self.assertEqual(st["helloContext"]["source"], "connect-time")
        self.assertIsNotNone(st["helloContext"]["connectedAt"])
        self.assertGreaterEqual(st["helloContext"]["ageSeconds"], 0)
        self.assertEqual(st["server"], VERSION)
