# Command-Line Client (CLI)

Source: https://prodocs.easyeda.com/en/api/guide/cli.html
Fetched: 2026-12-04 with a fetch tool that returns processed text, not the raw page. **Whole page: (summary, not verbatim).** Code blocks are as the tool returned them. The page is ~165k characters; only the first 100k were read. MCP mode, doc/format subcommands and later sections are not covered.

- Desktop client v4.1.70+ ships a CLI (`easyeda-pro`) plus a local bridge service in the client process; it can open/create projects, manage editor windows (sessions), run JavaScript in the editor with access to the extension API (`invoke`), query API/format docs, return JSON, and run as an MCP server (`--mcp stdio|http`). The browser/online edition does not support sessions or the bridge.
- Default Windows path `C:\Program Files\EasyEDA-Pro\easyeda-pro.exe`. PowerShell does not capture its stdout; use Git Bash or `| Out-String`.

```shell
easyeda-pro doctor
```

```json
{
	"ok": true,
	"value": {
		"endpoint": "EasyEDAProf126dbc1",
		"connected": false,
		"bridgeVersion": null,
		"versionMatch": null,
		"resultChannel": null
	},
	"logs": [],
	"durationMs": 207
}
```

```javascript
return {
	isClient: eda.sys_Environment.isClient(),
	isHalfOfflineMode: eda.sys_Environment.isHalfOfflineMode(),
	version: eda.sys_Environment.getEditorCurrentVersion()
};
```

- Data directory (offline/semi-offline): `%USERPROFILE%\Documents\EasyEDA-Pro`; `config.json` there holds `APP_PROJECT_DIR`. `SYS_FileSystem` read/write is limited to those directories (`SYS_FileSystem.getProjectsPaths()`).
- Response: `{"ok": true, "value": {}, "logs": [], "durationMs": 12}` or `{"ok": false, "error": {"code": "EXECUTION_ERROR", "message": "..."}}`. For `invoke`, `ok: true` only means the JavaScript ran.
- Commands: `activate`, `open`, `stop`, `doctor`, `session list|close|abort`, `mode switch|query`, `invoke`, `functions`, `doc api|external|format`, `format validate`; global `--help`, `--search <query>`, `--mcp stdio|http`.
- `invoke` options: `--session`, `--code` / `--code-file` (`-` = stdin), `--fn` (default `run`), `--args` (JSON, exposed as `__CLI__.args`), `--ext-uuid` (default `eda`), `--timeout` (default 60000 ms). Source is an async function body; Windows command line limit ~32 KB. On timeout the CLI returns `REQUEST_TIMEOUT` but the code keeps running.
- Code runs in the editor command space; `--ext-uuid` selects which extension's context (default `eda`).
