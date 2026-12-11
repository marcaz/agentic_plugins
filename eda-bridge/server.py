"""FC EDA Bridge server. Standard library only.

  WebSocket  ws://127.0.0.1:8776   <- the EasyEDA Pro extension connects here (it is the client)
  HTTP       http://127.0.0.1:8767 <- eda_client.py (or a project wrapper) talks to this
      GET  /status
      POST /rpc   {"op": "...", "path": ..., "args": [...], "params": {...}, "timeout": 60}

Run (keep it running):  python server.py   (from the eda-bridge plugin folder)
"""
import base64
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
WS_PORT = int(os.environ.get("FC_BRIDGE_WS_PORT", 8776))
HTTP_PORT = int(os.environ.get("FC_BRIDGE_HTTP_PORT", 8767))
PING_S = 4
LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.log")
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


# ---------------- minimal RFC 6455 ----------------
def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def ws_handshake(sock):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("closed during handshake")
        data += chunk
    headers = {}
    for line in data.decode("latin-1").split("\r\n")[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    key = headers.get("sec-websocket-key")
    if not key:
        raise ConnectionError("not a websocket request")
    accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    resp = ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n")
    proto = headers.get("sec-websocket-protocol")
    if proto:
        resp += f"Sec-WebSocket-Protocol: {proto.split(',')[0].strip()}\r\n"
    sock.sendall((resp + "\r\n").encode())


def ws_send(sock, text, opcode=0x1):
    payload = text.encode("utf-8") if isinstance(text, str) else text
    n = len(payload)
    if n < 126:
        head = struct.pack("!BB", 0x80 | opcode, n)
    elif n < 65536:
        head = struct.pack("!BBH", 0x80 | opcode, 126, n)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 127, n)
    sock.sendall(head + payload)


def ws_recv(sock):
    """Return (opcode, payload bytes) of one complete message (handles fragmentation)."""
    chunks, first_op = [], None
    while True:
        b1, b2 = _recv_exact(sock, 2)
        fin, op = b1 & 0x80, b1 & 0x0F
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack("!H", _recv_exact(sock, 2))[0]
        elif n == 127:
            n = struct.unpack("!Q", _recv_exact(sock, 8))[0]
        mask = _recv_exact(sock, 4) if b2 & 0x80 else None
        data = _recv_exact(sock, n)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if op >= 0x8:  # control frame
            return op, data
        if first_op is None:
            first_op = op
        chunks.append(data)
        if fin:
            return first_op, b"".join(chunks)


# ---------------- bridge state ----------------
class Bridge:
    def __init__(self):
        self.lock = threading.Lock()
        self.sock = None
        self.hello = None
        self.connected_at = None
        self.last_rx = None
        self.pending = {}  # id -> [Event, reply]
        self.next_id = 1

    def attach(self, sock):
        with self.lock:
            old = self.sock
            self.sock, self.hello, self.connected_at, self.last_rx = sock, None, time.time(), time.time()
        if old:
            try:
                old.close()
            except OSError:
                pass

    def detach(self, sock):
        with self.lock:
            if self.sock is sock:
                self.sock = None
                for ev, box in self.pending.values():
                    box.append({"ok": False, "error": "extension disconnected"})
                    ev.set()
                self.pending.clear()

    def send(self, obj):
        with self.lock:
            s = self.sock
        if not s:
            raise ConnectionError("extension not connected")
        ws_send(s, json.dumps(obj))

    def rpc(self, req, timeout):
        with self.lock:
            rid = self.next_id
            self.next_id += 1
            ev, box = threading.Event(), []
            self.pending[rid] = (ev, box)
        try:
            self.send(dict(req, kind="req", id=rid))
            if not ev.wait(timeout):
                return {"ok": False, "error": f"timeout after {timeout}s"}
            return box[0]
        finally:
            with self.lock:
                self.pending.pop(rid, None)

    def on_message(self, msg):
        self.last_rx = time.time()
        kind = msg.get("kind")
        if kind == "hello":
            self.hello = msg
            info = msg.get("info") or {}
            log(f"extension hello v{msg.get('version')} editor={info.get('editor')}")
        elif kind == "res":
            with self.lock:
                item = self.pending.get(msg.get("id"))
            if item:
                item[1].append(msg)
                item[0].set()

    def status(self):
        with self.lock:
            up = self.sock is not None
        return {"connected": up, "connected_at": self.connected_at, "last_rx": self.last_rx,
                "hello": self.hello, "ws": f"ws://{HOST}:{WS_PORT}"}


BRIDGE = Bridge()


def serve_ws_client(sock, addr):
    try:
        ws_handshake(sock)
    except Exception as e:
        log(f"handshake failed from {addr}: {e}")
        sock.close()
        return
    log(f"extension connected from {addr}")
    BRIDGE.attach(sock)
    try:
        while True:
            op, data = ws_recv(sock)
            if op == 0x8:
                break
            if op == 0x9:
                ws_send(sock, data, opcode=0xA)
                continue
            if op == 0x1:
                try:
                    BRIDGE.on_message(json.loads(data.decode("utf-8")))
                except ValueError:
                    pass
    except (ConnectionError, OSError) as e:
        log(f"extension link closed: {e}")
    finally:
        BRIDGE.detach(sock)
        try:
            sock.close()
        except OSError:
            pass


def ws_listener():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST, WS_PORT))
    srv.listen(4)
    log(f"websocket listening on ws://{HOST}:{WS_PORT}")
    while True:
        sock, addr = srv.accept()
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        threading.Thread(target=serve_ws_client, args=(sock, addr), daemon=True).start()


def pinger():
    while True:
        time.sleep(PING_S)
        try:
            BRIDGE.send({"kind": "ping", "t": time.time()})
        except Exception:
            pass


class Http(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/status":
            self._json(200, BRIDGE.status())
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/rpc":
            return self._json(404, {"error": "not found"})
        n = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._json(400, {"ok": False, "error": "bad json"})
        timeout = float(req.pop("timeout", 60))
        try:
            res = BRIDGE.rpc(req, timeout)
        except ConnectionError as e:
            res = {"ok": False, "error": str(e)}
        if req.get("op") in ("set_net", "repour", "invoke") or str(req.get("path", "")).endswith(("modify", "create", "delete")):
            log(f"WRITE {json.dumps(req)[:400]} -> ok={res.get('ok')}")
        self._json(200, res)


def main():
    threading.Thread(target=ws_listener, daemon=True).start()
    threading.Thread(target=pinger, daemon=True).start()
    httpd = ThreadingHTTPServer((HOST, HTTP_PORT), Http)
    log(f"http listening on http://{HOST}:{HTTP_PORT}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
