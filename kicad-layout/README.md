# kicad-layout

Lay out and autoroute a KiCad 10 board one section at a time with the
[KiCadRoutingTools](https://github.com/drandyhaas/KiCadRoutingTools) autorouter, reusing a proven
reference board where one exists, and watch every copper layer live (monitor page, replay, MP4).

## Contents

| Path | What |
|---|---|
| `skills/kicad-autoroute-layout/SKILL.md` | The workflow: scope questions, netlist + ERC, reference reuse, stackup, fanout and traced routing, finish, verify, live monitor, delivery |
| `kit/` | `kicad_layout_kit` scripts (see [`kit/README.md`](kit/README.md) for every tool and its arguments) |
| `kit/examples/odm046/` | Example configs from the ODM046 flight controller (6L/8L stackups, pours, rails, monitor config) |

## Requirements

- KiCad 10 (`kicad-cli` and the `pcbnew` Python module), headless Linux recommended.
- KiCadRoutingTools `v0.22.1` with its Rust router.
- Python: `scipy shapely sexpdata pillow numpy`; `rsvg-convert` for layer renders.

`kit/setup_cloud.sh` installs all of that on Ubuntu 24.04 (run as root).

## Install

```text
/plugin install kicad-layout@agentic-plugins
```

Then ask Claude to lay out or autoroute a KiCad board; the skill loads as
`kicad-layout:kicad-autoroute-layout`.
