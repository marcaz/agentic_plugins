# Upstream: kicad-pilot

This folder is a squashed `git subtree` of the third-party project
<https://github.com/Ssbullock/kicad-pilot> (MIT), pinned at commit
`c312d0f5862d0f4a839158f3e2a0ab6e30461679`.

It is a bundled tool, not a marketplace plugin: the MCP server needs its own `.venv`, and
marketplace installs are copied into `~/.claude/plugins/cache`, where that venv would not exist.

## Install / after moving or updating

```powershell
.\kicad-pilot\install.ps1
claude mcp add kicad-pilot --scope user -- E:/VTProjects/agentic_plugins/kicad-pilot/.venv/Scripts/python.exe E:/VTProjects/agentic_plugins/kicad-pilot/mcp_server.py
```

`install.ps1` creates `.venv`, writes `~/.kicad-pilot/config.json` (the KiCad "AI Chat" plugin finds
the install through it) and copies the AI Chat plugin into `Documents\KiCad\10.0\scripting\plugins`.

Notes:
- Use `-WithRouter` only when `vendor/KiCadRoutingTools` is missing (fresh machine). It also installs
  the router's `requirements.txt`, whose `ortools` pulls `protobuf>=6` and breaks `kicad-python`
  (needs `protobuf<6`); on Windows PowerShell 5.1 the step may also abort on pip's stderr warning.
  Afterwards undo it with
  `.venv\Scripts\python.exe -m pip uninstall -y ortools absl-py immutabledict pandas python-dateutil tzdata`
  and `.venv\Scripts\python.exe -m pip install "protobuf<6"`, then check with `pip check`.
  The working setup only needs `grid_router.pyd` in `vendor/KiCadRoutingTools/rust_router/`.
- Runtime state (`.venv`, `vendor/`, `.session_token`, `.conversations.json`, `.change_journal.jsonl`,
  `.attachments/`, `.renders/`, `.editor_state/`) is gitignored by `kicad-pilot/.gitignore`.

## Pull upstream updates

Read [the compatibility assessment](AUDIT.md#upstream) before pulling. The recorded split
commit was absent from the upstream main history inspected on 2026-12-15. Rehearse the
subtree merge on a separate branch and preserve local repair changes and tests.

```powershell
git subtree pull --prefix kicad-pilot https://github.com/Ssbullock/kicad-pilot main --squash
```

Then re-run `install.ps1` and update the pinned commit above.
