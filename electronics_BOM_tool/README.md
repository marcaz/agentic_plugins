# bomprice

Checks prices, stock, lead time and lifecycle for electronic parts on **DigiKey** and **Mouser**, with **Nexar/Octopart** available when you ask for it. It accepts single part numbers or a full Altium BOM export, and keeps every result in SQLite so you can see history and changes over time. You can use it from the command line, or from Claude Code and Claude Desktop through an MCP server.

Run the commands below from the bundled `electronics_BOM_tool` directory with Python 3.11+ and `uv` installed.

## 1. Get API keys (free)

| Source | Where | What to copy |
|---|---|---|
| DigiKey | developer.digikey.com → *Organizations* → create one → *Production Apps* → create an app with **Product Information V4** | Client ID, Client Secret |
| Mouser | mouser.com → *My Account* → *APIs* (api-hub) → register for the **Search API** | API key |
| Nexar (optional) | portal.nexar.com → create an app with **Supply** scope | Client ID, Client Secret |

Copy `.env.example` to `.env` and fill in the keys. Prices are requested in EUR from the DigiKey LT storefront (`DIGIKEY_SITE`). Mouser returns prices in your Mouser account's currency. If that isn't EUR, those lines are marked `priced in USD` and are left out of the total.

## 2. Command line

Install the dependencies:

```powershell
uv sync
```

Price two parts at a quantity of 10:

```powershell
uv run bomprice price STM32H743VIH6 STM32H753VIH6 --qty 10
```

Price a BOM for 5 boards. This writes `V_3.0.1_1_BOM_pricing.xlsx` next to the BOM:

```powershell
uv run bomprice bom V_3.0.1_1_BOM.xlsx --boards 5
```

Include Nexar/Octopart (all distributors). This uses Nexar quota:

```powershell
uv run bomprice price STM32H743VIH6 --nexar
```

Show stored history (no API calls):

```powershell
uv run bomprice history STM32H743VIH6
```

Show changes against data at least 7 days old (no API calls):

```powershell
uv run bomprice changes V_3.0.1_1_BOM.xlsx --days 7
```

Show API calls used today and the daily budget:

```powershell
uv run bomprice quota
```

**Rate limits.** A result stays fresh for 24 h (Nexar: 7 days) and is not fetched again before then. Add `--refresh` to force a new fetch. Each source has a daily budget in `.env`. When a source reaches it, the tool returns the last stored data with a warning instead of calling the API. Each DigiKey part costs one call. Mouser prices 10 parts per call. Nexar counts matched parts.

**BOM parsing.** The parser finds the header row on any sheet and uses `Manufacturer Part Number` (not your internal `Part Number`). It merges lines with the same MPN and removes notes after the MPN, such as `CS1005X7R103K500NR 7"REEL`. If the BOM has a shortened MPN, the tool accepts a single distributor part whose MPN starts with it and marks the line `matched <full MPN>`.

**Report flags.** `not found`, `low stock`, `lifecycle risk` (NRND, obsolete, EOL), `single source` (only one seller has the full quantity), `MOQ/break buys N`, and `matched` / `searched as` (the MPN was changed for the lookup).

## 3. Web GUI

Start the GUI. It opens a browser tab at http://127.0.0.1:8080:

```powershell
uv run bomprice-gui
```

Open it in a desktop window instead (pywebview with Edge WebView2, which ships with Windows 11):

```powershell
uv run bomprice-gui --native
```

Other options: `--port 8090` and `--no-browser`. `uv run python -m bomprice.gui` does the same as `bomprice-gui`.

- **BOM check.** Upload an Altium BOM (.xlsx/.csv) or pick a recent upload, set the number of boards and the sources, then press **Run**. A progress bar shows `37/84 – MPN`, and **Cancel** stops before the next distributor request; the parts not yet fetched use older stored data where it exists. The grid colours flags: red for not found, no price, lifecycle risk and no seller with the full quantity; yellow for low stock, single source and broker only. Every column has a filter under its header, and you can shift-click headers to sort by several columns. Click a row to open a side panel with every offer and its price breaks. **Download XLSX** gives the same report as `bomprice bom`.
- **Quick check.** Paste part numbers, one per line or separated by spaces, and set a quantity.
- **History.** Pick a cached part to see a price and stock chart and the stored snapshots. **Check changes** lists price, stock, lead-time and lifecycle changes across all cached parts.
- **Header.** Shows API calls used today against the daily budget for each source.

One lookup runs at a time, which protects the shared API quota. A running lookup carries on if you reload the page or close the tab. Nexar is off by default because of its small quota. Uploaded BOMs are kept in `data/uploads/`.

**Security.** The GUI listens only on 127.0.0.1. It rejects requests whose Host header is not `127.0.0.1`, `localhost` or `[::1]`, which blocks DNS rebinding. It also rejects websocket and Socket.IO traffic, and POST requests, whose Origin is another site. API keys stay on the server. The browser-storage secret comes from `BOMPRICE_GUI_SECRET` in `.env`; if that is not set, a random secret is generated once and saved to `data/.gui_storage_secret`. Do not open the port to the LAN. To share the tool, put a reverse proxy with HTTPS and a login in front of it.

## 4. Use from Claude

**As a plugin (recommended).** Install it from the Agentic Plugins marketplace:

```text
/plugin marketplace add marcaz/agentic_plugins
/plugin install bomprice@agentic-plugins
```

Claude Code asks for your DigiKey, Mouser and (optional) Nexar keys. The secrets go to Claude Code's credential store, not into a file. To change them later, run `claude plugin configure bomprice@agentic-plugins`. The plugin keeps its database and uploads in `~/.claude/plugins/data/bomprice-agentic-plugins/`, which survives plugin updates. You can also put a `.env` there for the other settings (budgets, currency, storefront). Keys you enter in the plugin take priority over the same keys in a `.env`. The first start installs the Python dependencies with `uv`, so it can take a minute. You need `uv` on your PATH.

**From this checkout**: `.mcp.json` in this folder registers the server for sessions opened here. It reads `.env` and `data/` from this folder. Set `BOMPRICE_HOME` to keep them somewhere else. To use it in every project, register it for your user:

```powershell
claude mcp add --scope user bomprice -- uv --directory "$((Get-Location).Path)" run bomprice-mcp
```

**Claude Desktop**: add the same server to `%APPDATA%\Claude\claude_desktop_config.json` under `mcpServers`. Use `uv` as the command and set its arguments to `["--directory", "<absolute path to electronics_BOM_tool>", "run", "bomprice-mcp"]`, substituting the bundle’s full path. Then restart Desktop.

Tools: `get_price`, `check_bom`, `price_history`, `price_changes`, `api_usage`. Example prompts:

- "Check the H743VIH6 and H753VIH6 now."
- "Price V_3.0.1_1_BOM.xlsx for 20 boards and list the problem lines."
- "What changed in the fc_h7 BOM since last week?"

**Weekly check**: create a Claude Desktop scheduled task with a prompt such as "Run check_bom on <absolute path to your BOM.xlsx> for 10 boards, then price_changes on the same file over 7 days, and summarise price rises, stock-outs and lifecycle changes."

## Tests

```powershell
uv run pytest
```

The tests use mocked HTTP and make no live calls.
