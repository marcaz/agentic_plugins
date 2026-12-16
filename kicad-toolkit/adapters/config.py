"""Print a client configuration for this checkout, without editing user settings."""
import argparse
import json
import os
from pathlib import Path
import sys


def render(client):
    worker = Path(sys.executable).absolute().as_posix()
    script = Path(__file__).resolve().with_name("mcp_server.py").as_posix()
    engine = Path(os.environ.get("KICAD_PYTHON") or
                  "C:/Program Files/KiCad/10.0/bin/python.exe").as_posix()
    env = {"KICAD_PYTHON": engine, "KICAD_PILOT_PYTHON": worker}
    entry = dict(command=worker, args=["-B",script], env=env)
    if client == "claude":
        return json.dumps({"mcpServers":{"kicad-toolkit":entry}}, indent=2, ensure_ascii=False)
    lines = ["[mcp_servers.kicad-toolkit]"]
    lines += [f"{key} = {json.dumps(entry[key],ensure_ascii=False)}" for key in ("command","args")]
    lines.extend(["","[mcp_servers.kicad-toolkit.env]"])
    lines += [f"{key} = {json.dumps(value,ensure_ascii=False)}" for key,value in env.items()]
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", choices=["claude","codex"])
    print(render(parser.parse_args().client))
