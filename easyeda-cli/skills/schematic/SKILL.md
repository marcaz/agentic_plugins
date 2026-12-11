---
name: schematic
description: Draw a modular, readable EasyEDA Pro schematic through the CLI - one page per functional block, parts placed in signal-flow order, pins wired with exact pin geometry, net labels between blocks, power and ground flags, No-Connect marks, and a schematic DRC gate. Use when creating or changing a schematic in EasyEDA Pro with easyeda-cli, placing parts, wiring pins, or fixing schematic DRC findings such as MISSDEVICE, isolated parts or overlaps.
---

# Modular schematic

Requires the `easyeda-cli` skill (contract, sessions, units). `W="node ${CLAUDE_PLUGIN_ROOT}/scripts/eda.mjs"`.

## Layout rules

- **One page per block** (Power, MCU, Sensors, Connectors...). A board with fewer than about 8
  parts may use one page with framed block regions (`sch-connect` ops `rect` + `text`).
- **Signal flow left to right**: inputs and connectors on the left, outputs on the right.
  Higher voltages above lower ones; ground flags point down.
- **Inside a block, wires** (`op:"wire"`). **Between blocks or pages, net labels** (`op:"net"`)
  with the same name on both sides. Power rails use power flags (`op:"power"`, `op:"ground"`).
- **Decoupling capacitors** sit right beside the pin they serve, one per supply pin, value as text.
- **Every unused pin** gets `op:"nc"`. An unmarked unused pin hides real omissions.
- Spacing: 100 units from the sheet edge, at least 60 units between part bodies, keep the title
  block (bottom right) clear. Grid 5 or 10 units.
- Net names: UPPER_CASE, functional (`USB_DP`, `I2C1_SCL`, `+3V3`, `VBAT`). Designators follow
  the editor's prefixes (R, C, U, J, D, L, Q, SW, Y).

## Steps

1. Pages: `$W run sch-pages --args '{"pages":["Power","MCU","IO"]}' --step sch-pages`.
   Use `value.pageMap[block]` as `pageName` from now on (online clients may keep the names P1..Pn).
2. Look at symbols before placing: `lib-find` with `"symbolGeometry":true` shows the body box and
   pin sides, so you can choose the rotation that points pins toward their partners.
3. Place, one page at a time, at most 25 parts per call, **with the final rotation**:
   `$W run sch-place --args-file place-power.json --step sch-place-power`.
   Check `value.failed` is empty; keep `value.placed[].pins` for planning wires.
4. Fix positions before wiring: `sch-update` moves/rotates parts without breaking them; it does
   not move wires, so do this before step 5.
5. Connect: `sch-connect` with ops in order: wires inside the block, then power/ground flags,
   then net labels, then `nc`. Pins are `"U1.3"` or `"U1.VIN"` (use the number when a name repeats).
   On `WIRE_CROSSES_BODY` move a part (step 4) or connect with a net label; use `force` only for a
   deliberate crossing. `WIRE_FAILED`: an end is on a No-Connect pin or on a net with another name.
   `sch-connect` draws on the canvas of the opened page; never draw wires, labels, text or frames with
   the `sch_Source*` calls in an online project (they are lost on reopen, see api-notes).
6. Check: `$W run sch-check --step sch-check`. Fix every error; read every warning.
7. View each page before telling the user it is done. Correctness: `$W run sch-view --args '{"pageName":"<page>"}' --step sch-view`
   (text: per part pin name → net, nets with their pins, single-pin nets, isolated parts, No-Connect marks; pins on other pages
   are marked ^; always current; `json:true` adds objects). Readability (crossing wires, labels on top of each other, parts
   touching the frame): one PNG per page, `sch-view` with `png:true` and `file` (absolute .png path that does not exist yet;
   optional `width`, `region`), or `screenshot` with `target:"page"`, which can show a stale image (api-notes).
8. `$W run save --step save`. Before the PCB work of an online project, prove the schematic is stored:
   `close`, `open`, `project-create {projectUuid}`, then `sch-check` must report the same net count
   and no isolated parts.

## Fixing check findings

| Finding | Fix |
|---|---|
| MISSDEVICE / MISSFOOTPRINT | `sch-update` with `repair:true` on that designator |
| Isolated part | it has no connection: wire it or remove it (`remove:true`) |
| Single-pin net | a label with no partner: fix the spelling or add the other side |
| Overlap | `sch-update` move, then redraw wires attached to the moved part |
| OBJECTOUTSIDESHEET | move the part or flag at least 100 units in from the border |
| Unconnected pin | wire it, or `nc` if it is unused by design |

Never use the Source `update` API directly (it breaks the device binding; see api-notes).
