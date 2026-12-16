---
description: Check the KiCad Pilot plugin settings (checkout folder, kicad-pilot venv, KiCad 10 Python) and that both MCP servers start
allowed-tools: Bash(powershell:*), PowerShell
---

Run this command and show the user its output exactly as printed:

```
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "${CLAUDE_PLUGIN_ROOT}/scripts/check_setup.ps1" -CheckoutDir "${user_config.checkout_dir}" -KicadPython "${user_config.kicad_python}" -Full
```

If a value shows up as an unexpanded `${user_config...}` placeholder, run it anyway: the script then reads the saved plugin settings itself. The script only reads files and starts the two MCP servers briefly to count their tools. It changes nothing.

Then summarise in one or two sentences:
- If every line is `[OK]`, say the plugin is set up correctly. If `/mcp` still shows a server as failed, suggest `/reload-plugins`.
- For each `[FAIL]` line, repeat its `fix:` hint. If a setting is wrong, tell the user to correct it under Plugins > KiCad Pilot > Settings, or with `claude plugin configure kicad-pilot@agentic-plugins`, then run `/reload-plugins` and this command again.

Do not edit the plugin settings or run install.ps1 yourself unless the user asks.
