# Verified API notes (EasyEDA Pro 4.1.128, online mode, 2026-12-11)

Each item was hit on a live client while building the smoke-test board. Re-check with
`doc api` on newer clients; remove items that no longer apply.

## Project and documents

- `dmt_Project.createProject`: passing `fileFormat` in online mode throws. Pass it only offline or
  half-offline (`project-create` does this).
- After creating a project the server adds the default board ("Board1") a few seconds later.
  Calling `createBoard` before it appears makes a second "Board1", and the Source APIs then fail
  with 原理图名称不唯一 ("schematic name not unique"). `project-create` polls up to 15 s first;
  `sch-pages` fails with `SCHEMATIC_NAME_DUPLICATE` if it happens anyway (delete the extra board in the editor).
- `modifySchematicPageName` is not predictable online: it returned false on a new project (pages stayed
  P1..Pn) and true later on the same project. After a true the project tree shows the new name about 2 s
  later and `waitForReady` does not wait for it; `sch-pages` polls the tree before it picks the next page
  (without that one page was renamed three times). The Source APIs follow the new name. Always use the
  `pageMap` that `sch-pages` returns; it also writes a title text on each page.
  `modifySchematicName` and `modifyPcbName` returned false online (not rechecked).
- `getProjectsPaths` is unavailable online; `waitForPersistReady` returns `{notApplicable:true}`.
- Source APIs (`sch_Source*`) address documents by name (projectId, schematicName, pageName);
  canvas APIs (`sch_Primitive*`, `pcb_*`) act on the active document: `openDoc` first.
- `sch_Document.waitForAllDocsConsistent` only works while a schematic page is the active tab.
- `dmt_Project.openProject` returns false when called right after `open` (the window is not ready):
  wait about 5 s and call `project-create {projectUuid}` again.

## Schematic

- `sch_SourcePrimitiveComponent.update` (move/rotate) drops the device and footprint binding:
  DRC then reports MISSDEVICE and MISSFOOTPRINT. Use the canvas `sch_PrimitiveComponent.modify`
  (`sch-update`). To repair a broken part: `sch-update` with `repair:true` (Source `replace` with
  the part's own LCSC number).
- Rotate at placement time where you can: `sch-update` does not move attached wires.
- Online mode, what reaches the cloud project (tested by closing the session and reopening the project):

  | Write | Persists |
  |---|---|
  | Source `sch_SourcePrimitiveWire.add`, `sch_SourcePrimitiveAttribute.addNetLabel`, `sch_SourcePrimitiveText.add`, `sch_SourcePrimitiveRectangle.add` | No. Gone after reopen, with or without `save`, written before or after the page was opened. Every pin then has no net and the PCB DRC reports Netlist Error "Import Changes". |
  | Source `sch_SourcePrimitiveComponent.add` / `addNetFlag` / `remove`, `sch_SourcePin.setNoConnect` | Yes. `setNoConnect` also without `save`; the others were tested with `save`. |
  | Canvas `sch_PrimitiveWire.create`, `sch_PrimitiveComponent.createNetFlag`, `sch_PrimitiveText.create`, `sch_PrimitiveRectangle.create`, the canvas `delete` calls | Yes, also without `save` (the canvas syncs its edits). Still run `save`. |

  The lost Source primitives look fine until the session ends: the canvas shows them, the netlist and
  `sch-check` count them, `sch_Document.save` returns true, `getPersistState` shows nothing pending and
  `waitForPersistReady` answers `notApplicable`. So the Source write is not uploaded and `save` does not
  upload it either; it is not a stale canvas copy overwriting it. Do not draw with those four Source calls online.
- `sch-connect` and the titles of `sch-pages` therefore use the canvas APIs on the opened page (`openDoc`
  + `waitForAllDocsConsistent`). Only `nc` is a Source call (there is no canvas call for a component pin).
  Verified: every op was still there after `save`, close and reopen.
- Canvas details found while changing it:
  - `sch_PrimitiveWire.create(line, net)` puts the net name on the wire group; this is the net label of
    `sch-connect` `op:"net"`. It throws `create failed!` when an end is on a No-Connect pin.
  - `sch_PrimitiveAttribute.createNetLabel(x, y, net)` on a wire names that wire and returns undefined. On a
    bare pin point it adds its own 30-unit wire to the right of the point (through the part on a left-side
    pin), so `sch-connect` keeps a stub of at least 10 for `op:"net"`. `sch_PrimitiveAttribute.delete` does
    nothing: delete the wire to remove its label.
  - `sch_PrimitiveComponent.createNetFlag(type, net, x, y, rotation)` turns the other way round than Source
    `addNetFlag`: 90 and 270 are swapped (seen in a render; `sch-connect` mirrors the angle).
  - `sch_PrimitiveRectangle.create(x, y, w, h)` takes the top-left corner and extends down; Source `add`
    takes the bottom-left corner. `getState_TopLeftY` of a Source-made rectangle reads its bottom Y.
  - `sch_Document.getElementsInRegion({projectId, schematicName, pageName, region})` lists wires, net labels,
    flags, text and parts of a page with their nets: the quickest way to compare a page before and after a reopen.
- Net flags: type `Power` or `Ground`; the rotation must match the pin side (`sch-connect` picks it).
- `dmt_EditorControl.getCurrentRenderedAreaImage` (the `screenshot` snippet) can return the picture from
  before the latest edits (seen on three calls in a row on a schematic page).
  `sch_Document.renderRegion({..., region, width, format:'png'})` renders the current data; save its
  `value` (a File) with `sys_FileSystem`.
- `sch_Drc.check(true, false, true)` returns verbose items; `sch_Netlist.getNetlist('JLCEDA')`
  gives the netlist used for isolated-part and single-pin-net checks.

## PCB

- Outline: `pcb_PrimitivePolyline.create('', 11, polygon, width)`. A Line primitive on layer 11
  is not a closed outline.
- `pcb_Document.importChanges(undefined, true)` imports from the schematic without a dialog.
- Pour names are upper-cased by the canvas: match `/^cli-/i` when replacing.
- Region names are not stored (read back undefined): remove regions by id or rule set.
- `pcb_Document.getAllPrimitivesByNet` returns objects without getters: filter
  `pcb_PrimitiveLine.getAll()` / `pcb_PrimitiveVia.getAll()` by net instead.
- Autorouting: `startAutoRouting({optimization: 2 /*ULTRA_FAST*/, existingPrimitiveMode, engineConfig})`
  then poll `getAutoJobStatus` until `completed`. Width classes go in `engineConfig.classes`.
- `pcb_Drc.checkDetailed({includeGroups: true})` gives `state`, `totalCount`, `violations` with
  positions in mil and the two object ids (`obj1`, `obj2`), which `pcb-track delete` accepts.
- `getRatlines({limit})` returns `{items, total}`; `total` is the unrouted count. Pads joined only by a
  rebuilt pour count as connected, so 0 ratlines of GND means every GND pad is on the pour (`pcb-check`
  `padsOnPour`). A pad the pour cannot reach shows as a ratline and as DRC "No Connection".
- Pad and track getters (`getState_X/Y/Net`, `StartX`...) and `pcb_Net.getNetLength` are in mil.
- `pcb_PrimitiveVia.create(net, x, y, hole, diameter, 2)` makes a SUTURE (stitching) via; `getState_ViaType`
  reads 2 back. `pcb-stitch` marks its vias this way.
- A screenshot `file` must be a Windows path (`C:/...`). Git Bash `$PWD` gives `/tmp/...`, which the client
  writes to `C:\tmp\...`.

## Autorouter engine (ULTRA_FAST, `engineConfig`)

Found on the smoke-test board, 14 routing runs, 2026-12-11. `pcb-route` returns the config it sent.

- The engine ignores pours. A net not in `skipNets` is routed in full with tracks and vias, also when the
  pours exist, when `engineConfig.pours` declares them, and in a second pass with `existing:"keep"`.
  `engineConfig.pours` with GND routed also put GND vias beside the USB-C shell slots (2 DRC errors).
- Pour-first ground works: `skipNets:["GND"]`, `pcb-pour`, `pcb-stitch`, `pcb-check`. A net can be in a class
  and in `skipNets` at once.
- A class without `width` is accepted; its nets get the design-rule width (10 mil here). Nets in no class
  also get 10 mil, so signals need an explicit 8 mil class (`tidy` adds one).
- Classes with `priority` and a later catch-all `nets:["*"]` class work together: the power nets keep their class.
- `existing:"keep"`: kept stubs are widened to the class width; a kept stub can stay under the new track.
- Track ends are on a grid, about 1 mil off the pad centre, joined by a tiny segment. `pcb-score` ignores
  segments under 3 mil when it counts bends and corners.
- `fan.apron` (default on): near fine-pitch pads tracks leave straight along the pad axis. From a hand-drawn
  stub with a via this gave a 0.75 mm run past the stub end and a hump, or an extra via 1.2 mm beside the
  stub via. `engine:{fan:{apron:0}}` gave the direct 45-degree exit. `fan.exit:0` changed nothing.
- `cost.via`: 60 still added that extra via, 200 and 400 did not.
- `corner.chamfer` (mil) cuts corners after routing: with 0 a hump at a stub end stayed 0.9 mm higher than
  with 30. Bends stay 45 degrees; no arcs are drawn.
- `skipNets` alone did not protect the pads of the skipped net: the router ran a VBUS track across the USB-C GND pad
  A1B12 (a short); `padClearance` and a class neck did not stop it. `pcb-route` `guardSkipped` (default 0.15 mm) now puts
  temporary no-wire keep-outs on the SMD pads of skipped nets (polygon pads too) and removes them after the job; it fails with
  `GUARDS_LEFT` if any remain (delete those regions by hand).
- With the apron off a power track can pass between a connector's GND pads and the rest of the pour and
  cut them off (seen once: J1 shell pad and B1A12). `padsOnPour` reports it.

## Looking, placing, scoring (verified 2026-12-11/12)

- `pcb-dump` reads the whole board in one call (mm, board frame, `docs/dump-format.md`); `view` and `place.mjs` work from
  that evidence without calling the editor. Costs: `view text` ~500 tokens (1.6 KB), `view png` 700 px ~480 tokens, editor
  screenshot ~2450 tokens and 1-8 s. `sch-view` gives per-page pin → net text, optional PNG.
- Rotation is counter-clockwise positive on the top side (pads within 2 µm of the placer's prediction). Bottom side not tested.
- `pcb-place` checks overlaps on pad boxes + 0.2 mm clearance (`box:"pads"` default, `"bbox"` includes silkscreen); tight gaps are
  listed in `overlapGapsMm`. 0.25 mm pad gaps pass JLCPCB DRC.
- Score on tight boards: GND joint tracks count as pour-net track and short detours weigh heavily, so the score stays below 85
  (35 × 25 board 92.9, 18 × 14 board 78.0, both DRC clean). Rule there: DRC clean and no net ratio above 1.6, then stop.

## Known limitations (4.1.128)

- `startAutoLayout` overlapped U1 on J1: do not use it; use `place.mjs`.
- `rollbackCommandGroup` returned true but did NOT restore part positions: re-place from a dump instead.
- `pcb-check` `padsOnPour` lists both ends of a GND ratline as unconnected; one of them may be a false report.
- `place.mjs` ignores silkscreen: designators can end upside down or off the board. `place.mjs --auto-size` stops early (try `--board` 1 mm smaller).
- Bottom-side parts are untested in the placer and `pcb-dump`.
- Canvas wire API: see Schematic above (the Source wire/label/text/rectangle writes are lost online).

## Manufacturing and files

- `sys_FileSystem.saveFileToFileSystem` never overwrites: export to a new folder each time.
- `pcb_ManufactureData.getGerberFile`, `getBomFile(name,'xlsx')`, `getPickAndPlaceFile(name,'xlsx','mm')`,
  `get3DFile(name,'step',...)`, `getInteractiveBomFile`, `getPcbInfoFile` all work online.
  `getManufactureData` is for private deployments only.
- `getPcbOrderUrl`, `getSmtComponentsOrderUrl`, `getComponentsOrderUrl` create real order data and
  run no DRC. Never call `place*Order`.

## USB-C receptacle fan-out (TYPE-C-31-M-12 and similar)

Two recipes: roomy board (first) and tight board (second, after place.mjs shrank the board to 18 × 14 mm).

The autorouter likes to run VBUS past the NPTH locating holes and drop GND vias beside the shell
slots (hole-to-hole 0.3 mm). What worked:

1. Remove any keep-outs (`pcb-keepout {all:true}`) and clear copper (`pcb-track {op:"clear", net:"*"}`).
2. Stub VBUS pads 1.5 mm away from the board edge at 12 mil with a via (`op:"stub", via:true`).
3. Stub CC1/CC2 1.0 mm away from the edge at 8 mil.
4. Join the two VBUS vias on the bottom layer yourself:
   `{op:"track", net:"VBUS", layer:2, widthMil:16, pointsMm:[[x1,y],[x2,y]]}` (the stub results give the end points).
5. Put the CC resistors in line above their pads (2.3 mm above the pad centre, CC pad down) and the input
   capacitor on the line from the VBUS via to the regulator pin: the tracks come out straight.
6. `pcb-route {preset:"tidy", existing:"keep", skipNets:["GND"], engine:{fan:{apron:0}}, classes:[{name:"PWR",nets:["+3V3"],width:20}]}`,
   then `pcb-pour`, `pcb-stitch`, `pcb-check`, `pcb-score`. Result on the smoke-test board: 2 vias besides
   the 6 stitching vias, score 93, DRC passed.
7. If GND is routed with tracks instead (no `skipNets`): delete stray vias the DRC names
   (`op:"delete", ids:[...]`), then re-pour and re-check.

Round or rectangular keep-outs around the pads made it worse.

### Tight-board variant (18 × 14 mm, verified live 2026-12-12)

1. VBUS A4B9: stub up 1.5 mm, 12 mil, with via.
2. VBUS B4A9: `track` up 0.9 mm, then 45 degrees outward 0.6 / 0.6 mm, then a via. A straight-up via hits R2 when it sits tight.
3. Join the two VBUS vias on the bottom layer, 16 mil.
4. Tie each GND pad A1B12 and B1A12 with a 10 mil track to the nearest shell THT pad (J1.4 / J1.1); otherwise the pour cuts them off.
5. `pcb-route` with `existing:"keep"`, `engine:{fan:{apron:0}}`, `skipNets:["GND"]` as above.

## Editing existing boards (verified live on 4.1.128, 4-layer board, 2026-12-23)

- **Splits are not saved.** A new track that ends on another track splits that track on screen. After save, close and reopen the old track
  is whole again, or missing if one half was edited. Draw both halves yourself. `propose_route` does; `save_and_verify` finds the rest.
- **Timed-out invokes keep running** and every `pcb_*` call acts on the active document. A test script that had timed out deleted a net on another
  board after the tab was switched. Check the active document before every write step; `globalThis` survives between invokes, so long
  jobs can be started in one call and polled in the next.
- **Stale results right after edits.** Six "No Connection" errors and three ratlines with equal ends disappeared after `startCalculatingRatline()`.
- **Undo.** `undoLastCommandGroup()` restored a created track, a deleted track and a moved part when called right after the commit. After a pour rebuild
  and DRC it returned true and changed nothing. `undo_proposal` therefore draws the old copper again and compares the board hash.
- **Teardrops** of deleted tracks sometimes stay behind (13 in one case, none in another) and cause DRC errors. No getter lists them. They are `TEARDROP`
  records in `sys_FileManager.getDocumentSource()`; `setDocumentSource()` without them worked. On load the editor merges straight track pairs.
- **Footprint copper** (solder jumpers) is not in the pads. `pcb_Primitive.findPrimitives({types:["Fill"]})` returns `layerId`, `net`, `bbox`, `componentId`.
  `bbox` filters are `{left, right, top, bottom}` in mil.
- `checkDetailed` distances are in 10 mil units. Pad positions are rounded to 0.1 mil.
- **ULTRA_FAST and rules.** Without `engineConfig.rules` it reads clearances from the board but takes the smallest legal via (log line `auto-cal ... via 18/11.811` on
  a board with default 24/12). `pcb-route` now sends the rules. With `existing:"keep"` it was still at 20 % after two minutes when asked to complete one net on a
  dense board: use `propose_route` for that.
- **External routers.** `pcb_ManufactureData.getDsnFile()` exports all copper but one clearance for everything. `pcb_Document.importAutoRouteSesFile(file)` adds the session's tracks and
  vias to the existing copper (0.03 mil offset). Not tried with a real router.
