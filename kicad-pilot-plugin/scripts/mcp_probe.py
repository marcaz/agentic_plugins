"""Start an MCP stdio server, run initialize + tools/list, print the tool count. Exit 1 on failure.

Usage: python -I mcp_probe.py <command> [args...]
"""
import json
import subprocess
import sys
import threading


def main() -> int:
    cmd = sys.argv[1:]
    if not cmd:
        print("no server command given")
        return 1
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, encoding="utf-8")
    except OSError as e:
        print(e)
        return 1
    timer = threading.Timer(60, p.kill)
    timer.start()
    try:
        def send(msg):
            p.stdin.write(json.dumps(msg) + "\n")
            p.stdin.flush()

        def read(want_id):
            for line in p.stdout:
                line = line.strip()
                if not line:
                    continue
                msg = json.loads(line)
                if msg.get("id") == want_id:
                    return msg
            raise RuntimeError("server exited before answering")

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "kicad-pilot-check-setup", "version": "1"}}})
        read(1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        print(len(read(2)["result"]["tools"]))
        return 0
    except Exception as e:  # noqa: BLE001 - report any failure as one line
        print(f"{type(e).__name__}: {e}")
        return 1
    finally:
        timer.cancel()
        p.kill()


if __name__ == "__main__":
    sys.exit(main())
