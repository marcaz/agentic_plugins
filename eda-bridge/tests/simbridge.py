"""Run the simulated editor (tests/fake_editor.js) behind the real local server over loopback.

    with SimBridge(world={...}, fail={"ns.fn": "message"}) as sim:
        sim.rpc("sheet_state")            # eda_client.rpc through server.Http and the WebSocket
        sim.inspect()                     # {"world": ..., "log": {"calls","writes","pcbCalls","approvals","prompts"}}

All data is synthetic (tests/fake_editor.js fixture). Requires Node with the built-in WebSocket.
"""
import contextlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
from unittest.mock import patch

import eda_client as cli
import server

FAKE = Path(__file__).with_name("fake_editor.js")
NODE = shutil.which("node")

RUNNER = r"""
const fake = require(process.argv[1]);
const spec = JSON.parse(process.argv[3]);
fake.boot({url:process.argv[2], world:spec.world, fail:spec.fail}).then(env => {
  const lines = require("node:readline").createInterface({input:process.stdin});
  lines.on("line", text => {
    const cmd = JSON.parse(text);
    if (cmd.cmd === "set") Object.assign(env.world, cmd.world);
    process.stdout.write(JSON.stringify({world:env.world, log:env.log}) + "\n");
  });
  lines.on("close", () => process.exit(0));
});
"""


class SimBridge:
    def __init__(self, world=None, fail=None, token="synthetic"):
        self.spec = {"world": world or {}, "fail": fail or {}}
        self.token = token
        self.node = None

    def __enter__(self):
        stack = self.stack = contextlib.ExitStack()
        try:
            listener = stack.enter_context(socket.socket())
            http = stack.enter_context(server.ThreadingHTTPServer(("127.0.0.1", 0), server.Http))
            stack.enter_context(patch.object(server, "BRIDGE", server.Bridge()))
            stack.enter_context(patch.object(server, "log"))
            stack.enter_context(patch.object(server, "HTTP_PORT", http.server_port))
            stack.enter_context(patch.object(cli, "HTTP", f"http://127.0.0.1:{http.server_port}"))
            stack.enter_context(patch.dict(os.environ, FC_BRIDGE_TOKEN=self.token))
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(10)
            threading.Thread(target=http.serve_forever, daemon=True).start()
            stack.callback(http.shutdown)
            url = f"ws://127.0.0.1:{listener.getsockname()[1]}"
            self.node = subprocess.Popen([NODE, "-e", RUNNER, str(FAKE), url, json.dumps(self.spec)],
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
            stack.callback(self._stop)
            sock, addr = listener.accept()
            threading.Thread(target=server.serve_ws_client, args=(sock, addr), daemon=True).start()
            for _ in range(250):
                if server.BRIDGE.hello:
                    break
                time.sleep(.02)
            else:
                raise RuntimeError("simulated editor did not connect")
        except BaseException:
            stack.close()
            raise
        return self

    def __exit__(self, *exc):
        return self.stack.__exit__(*exc)

    def _stop(self):
        if self.node.poll() is None:
            try:
                self.node.stdin.close()
                self.node.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                self.node.kill()
                self.node.wait()
        if self.node.stdout:
            self.node.stdout.close()

    @property
    def hello(self):
        return server.BRIDGE.hello

    def rpc(self, op, **kw):
        """eda_client.rpc: exits (SystemExit) on refusal or failure."""
        return cli.rpc(op, **kw)

    def http(self, body):
        """Raw POST /rpc; returns the {"ok", "result"|"error"} envelope."""
        return cli._http("/rpc", body)

    def inspect(self, world=None):
        """Return the fake editor's world and call log; optionally merge top-level world keys first."""
        cmd = {"cmd": "set", "world": world} if world else {"cmd": "inspect"}
        self.node.stdin.write(json.dumps(cmd) + "\n")
        self.node.stdin.flush()
        return json.loads(self.node.stdout.readline())
