"""FC EDA Bridge server. Standard library only.

  WebSocket  ws://127.0.0.1:8776   <- the EasyEDA Pro extension connects here (it is the client)
  HTTP       http://127.0.0.1:8767 <- eda_client.py (or a project wrapper) talks to this
      GET  /status
      POST /rpc   {"op": "...", "path": ..., "args": [...], "params": {...}, "timeout": 60}
      POST /auth  {} -> {"accepted": bool}  (checks the Bearer token, never echoes it)

Run (keep it running):  python server.py   (from the eda-bridge plugin folder)
"""
from policy import classify
from version import PROTOCOL, VERSION
import base64
import hashlib
import hmac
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
# apply_plan kinds that need the exact extension release (not only the protocol).
VERSIONED_KINDS = ("project-begin", "project-next", "sheet-edit")
LOGGED_KINDS = ("project-begin", "project-next", "schematic", "sheet-edit")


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


def windows_peer_image(sock):
    """Match the reverse loopback TCP tuple to its owning Windows process."""
    if sys.platform != "win32":
        return None
    import ctypes as ct
    from ctypes import wintypes as wt

    peer, port = sock.getpeername()
    host, local_port = sock.getsockname()
    if host != HOST or peer != HOST:
        return None
    table = ct.windll.iphlpapi.GetExtendedTcpTable
    size = wt.DWORD()
    # TCP_TABLE_OWNER_PID_ALL = 5, ERROR_INSUFFICIENT_BUFFER = 122.
    if table(None, ct.byref(size), False, socket.AF_INET, 5, 0) != 122:
        return None
    buf = ct.create_string_buffer(size.value)
    if table(buf, ct.byref(size), False, socket.AF_INET, 5, 0):
        return None
    address = int.from_bytes(socket.inet_aton(HOST), "little")
    match = (address, socket.htons(port), address, socket.htons(local_port))
    count, = struct.unpack_from("<I", buf)
    for i in range(count):
        # MIB_TCPROW_OWNER_PID has six DWORD fields, beginning with connection state.
        state, src, sport, dst, dport, pid = struct.unpack_from("<6I", buf, 4 + 24*i)
        if state != 5 or (src, sport, dst, dport) != match:
            continue
        kernel = ct.WinDLL("kernel32")
        kernel.OpenProcess.restype = wt.HANDLE
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            length = wt.DWORD(32768)
            path = ct.create_unicode_buffer(length.value)
            if kernel.QueryFullProcessImageNameW(wt.HANDLE(handle), 0, path, ct.byref(length)):
                return path.value
        finally:
            kernel.CloseHandle(wt.HANDLE(handle))
    return None


def trusted_origin(sock, origin):
    if not origin:
        return True
    configured = os.environ.get("FC_BRIDGE_WS_ORIGIN")
    if configured:
        return origin == configured
    if origin != "https://pro.easyeda.com" or not os.environ.get("ProgramFiles"):
        return False
    expected = os.path.join(os.environ["ProgramFiles"], "easyeda-pro", "easyeda-pro.exe")
    return os.path.normcase(windows_peer_image(sock) or "") == os.path.normcase(expected)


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
    origin = headers.get("origin")
    if not trusted_origin(sock, origin):
        raise ConnectionError("unexpected WebSocket Origin")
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
        self.hello_at = None
        self.connected_at = None
        self.last_rx = None
        self.pending = {}  # id -> [Event, reply]
        self.next_id = 1
        self.sending = threading.Lock()

    def attach(self, sock):
        with self.lock:
            old = self.sock
            self.cancel_pending()
            self.sock, self.hello, self.hello_at = sock, None, None
            self.connected_at, self.last_rx = time.time(), time.time()
        if old:
            try:
                old.close()
            except OSError:
                pass

    def detach(self, sock):
        with self.lock:
            if self.sock is sock:
                self.sock = None
                self.cancel_pending()

    def cancel_pending(self):
        for ev, box in self.pending.values():
            box.append({"ok": False, "error": "connection changed, effects unknown"})
            ev.set()
        self.pending.clear()

    def send(self, obj):
        with self.lock:
            s = self.sock
        if not s:
            raise ConnectionError("extension not connected")
        with self.sending:
            ws_send(s, json.dumps(obj))

    def rpc(self, req, timeout):
        category = classify(req)
        with self.lock:
            sock = self.sock
            if req.get("op") == "apply_plan":
                hello = (self.hello or {}).get("info", {})
                expected = req["params"]["expected"]
                if req["params"].get("kind") in VERSIONED_KINDS and hello.get("extension") != VERSION:
                    return {"ok": False, "error": req["params"]["kind"].split("-")[0]
                            + " commands require a matching extension"}
                if hello.get("protocol") != PROTOCOL or expected.get("session") != hello["context"].get("session"):
                    return {"ok": False, "error": "stale session or unsupported extension"}
                req = dict(req, deadline=int((time.time() + timeout) * 1000))
            elif category != "read":
                return {"ok": False, "error": "blocked " + category + " operation, use a reviewed plan"}
            if not sock:
                raise ConnectionError("extension not connected")
            rid = self.next_id
            self.next_id += 1
            ev, box = threading.Event(), []
            self.pending[rid] = (ev, box)
        try:
            with self.sending:
                ws_send(sock, json.dumps(dict(req, kind="req", id=rid)))
            if not ev.wait(timeout):
                return {"ok": False, "error": f"timeout after {timeout}s"}
            return box[0]
        finally:
            with self.lock:
                self.pending.pop(rid, None)

    def on_message(self, msg, sock):
        with self.lock:
            if sock is not self.sock:
                return
            self.last_rx = time.time()
            if msg.get("kind") == "hello":
                self.hello = msg
                self.hello_at = time.time()
            elif msg.get("kind") == "res":
                item = self.pending.pop(msg.get("id"), None)
                if item:
                    item[1].append(msg)
                    item[0].set()

    def status(self):
        with self.lock:
            up = self.sock is not None
            hello, at = self.hello, self.hello_at or self.connected_at
        # The hello is captured once when the extension connects. It is never the live context.
        label = {"source": "connect-time", "connectedAt": at,
                 "ageSeconds": None if at is None else max(0.0, time.time() - at)}
        return {"server": VERSION, "protocol": PROTOCOL, "connected": up, "connected_at": self.connected_at,
                "last_rx": self.last_rx, "hello": hello, "helloContext": label, "ws": f"ws://{HOST}:{WS_PORT}"}


BRIDGE = Bridge()


def matches_project(msg, target):
    if not isinstance(msg, dict) or msg.get("kind") != "hello":
        return False
    info = msg.get("info")
    ctx = info.get("context") if isinstance(info, dict) else None
    return (isinstance(ctx, dict) and ctx.get("project") == target and info.get("protocol") == PROTOCOL
            and info.get("extension") == VERSION)


def serve_ws_client(sock, addr):
    try:
        ws_handshake(sock)
    except Exception as e:
        log(f"handshake failed from {addr}: {e}")
        sock.close()
        return
    # Optional isolation for testing with several auto-reconnecting editor windows.
    target = os.environ.get("FC_BRIDGE_PROJECT")
    attached = not target
    if attached:
        BRIDGE.attach(sock)
    else:
        sock.settimeout(15)
    try:
        while True:
            op, data = ws_recv(sock)
            if op == 0x8:
                break
            if op == 0x9:
                with BRIDGE.sending:
                    ws_send(sock, data, opcode=0xA)
                continue
            if op == 0x1:
                try:
                    msg = json.loads(data.decode("utf-8"))
                    if not attached:
                        if not matches_project(msg, target):
                            break
                        sock.settimeout(None)
                        BRIDGE.attach(sock)
                        attached = True
                    BRIDGE.on_message(msg, sock)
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

    def trusted(self):
        return (not self.headers.get("Origin") and
                self.headers.get("Host") in (f"{HOST}:{HTTP_PORT}", f"localhost:{HTTP_PORT}"))

    def do_GET(self):
        if not self.trusted():
            return self._json(403, {"error": "local calls only"})
        if self.path == "/status":
            self._json(200, BRIDGE.status())
        else:
            self._json(404, {"error": "not found"})

    def authorized(self):
        token = os.environ.get("FC_BRIDGE_TOKEN")
        given = self.headers.get("Authorization") or ""
        return bool(token) and hmac.compare_digest(given.encode(), ("Bearer " + token).encode())

    def do_POST(self):
        if not self.trusted() or self.headers.get_content_type() != "application/json":
            return self._json(403, {"error": "local JSON calls only"})
        if self.path == "/auth":
            # Reports only whether this client's token would be accepted for writes.
            return self._json(200, {"accepted": self.authorized()})
        if self.path != "/rpc":
            return self._json(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= 32 * 1024 * 1024:
                raise ValueError()
            req = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._json(400, {"ok": False, "error": "bad json"})
        try:
            timeout = float(req.pop("timeout", 60))
            if not 0 < timeout <= 1800:
                raise ValueError()
            category = classify(req)
            if req.get("op") == "apply_plan":
                if not self.authorized():
                    return self._json(200, {"ok": False, "error": "set FC_BRIDGE_TOKEN on server and client for writes"})
            res = BRIDGE.rpc(req, timeout)
            if category != "read":
                operation = (req.get("params") or {}).get("kind")
                if operation not in LOGGED_KINDS:
                    operation = "other"
                log(f"category={category} operation={operation} ok={res.get('ok')}")
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            res = {"ok": False, "error": "invalid request"}
        except OSError:
            res = {"ok": False, "error": "extension connection lost, effects unknown"}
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
