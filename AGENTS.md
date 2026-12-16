# Agentic Plugins development

- The Windows KiCad repair toolkit lives in kicad-toolkit. Run its engine and tests with KiCad 10's bin/python.exe. The MCP client process uses the separate Pilot Python environment. Keep runtime dependencies isolated.
- Run changes against disposable copies. Preserve user designs, project rules, original pad nets, locks, grouped items and untouched geometry. Treat incomplete checks and stale snapshots as failures. Any user-facing live mutation requires a matching reviewed candidate and explicit authorization.
- Use integer nanometres for geometry and exact net names. Keep board-specific coordinates, UUIDs, routes and user projects out of the toolkit. Use fixture configuration to specify a private benchmark. Do not commit generated projects or test output.
- Keep the existing Pilot subtree operational. Develop upstream changes in the independent local fork. Publication and submodule conversion require a separate user decision.
- For tests run the toolkit unittest suite from its own directory, then run isolated benchmarks. Check DRC including unconnected items, zone refill, schematic parity and actual scope, even if the router reports success.
- Keep unrelated plugins and user tool registrations untouched.
