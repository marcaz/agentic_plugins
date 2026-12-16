# Upstream: electronics-agent-kit

Two files in this plugin are adapted from
[o2scale/electronics-agent-kit](https://github.com/o2scale/electronics-agent-kit) at commit
`705ba32a6d92c6182e1889d97a818ce73f3ee6f3` (MIT, Copyright (c) 2025 o2scale; full text in
[LICENSE-upstream](LICENSE-upstream)). They were reviewed on 2026-12-16.

| Ours | Upstream | Changes |
|---|---|---|
| `skills/platformio/SKILL.md` | `.agent/skills/platformio/SKILL.md` | Narrower description. Install with `uv tool install platformio` instead of downloading and running `get-platformio.py`. New "Connected hardware: ask first" section (upload, erase, monitor and debug need the user's yes). Windows COM-port notes. `allowed-tools` dropped. |
| `agents/firmware-engineer.md` | `.agent/agents/firmware-agent.md` | Renamed. Description narrowed to firmware only. `skills:` lists only `platformio`; upstream also named `embedded-c` and `rtos-patterns`, which don't exist there. Same hardware rule as the skill. |

Left out on purpose: the schematic, PCB, verification and BOM agents, the `kicad-cli` and `kicad-file-format`
skills, the workflows, and the TypeScript KiCad IPC client. Other plugins in this repository (`kicad-layout`,
`kicad-pilot`, `bomprice`, `easyeda-cli`) already cover them, and the client does not work yet.

## Updating

Compare the two upstream files with the pinned commit:

```powershell
git diff --no-index <old upstream copy> <new upstream copy>
```

Then carry over the useful changes by hand, keeping the changes above, and update the commit in this file.
