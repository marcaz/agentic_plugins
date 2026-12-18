# Reviewing a schematic circuit

Use these commands from the bridge directory with private files outside the checkout. The circuit commands below read files only. A schematic snapshot supplies the original document identities, geometry and pin assignments. A later snapshot supplies independent readback.

```powershell
python eda_client.py circuit-plan before.json spec.json --out circuit.json
python eda_client.py circuit-preview before.json circuit.json --out comparison.svg
python eda_client.py circuit-verify before.json after.json circuit.json
```

For example, this spec connects two existing parts on one sheet. Replace the illustrative page ID, exact net and pin identifiers with reviewed values from the snapshot.

```json
{
  "connections": [
    {"page":"sheet-A","net":"CAN_TX","from":"U1.7","to":"U2.1"},
    {"page":"sheet-A","net":"CAN_RX","from":"U1.8","to":"U2.4"}
  ]
}
```

Use a physical pin number for each endpoint. The geometry planner also accepts a name when exactly one pin on the page matches the complete identifier. It resolves names to numbers in the plan. Engineering checks for new parts require physical numbers. An NC pin, a conflicting assignment, an ambiguous unit, a missing page or a partially read snapshot blocks planning. An empty string represents an unassigned pin. The planner makes no assumptions about generated net names.

For new devices, include [engineering evidence](ENGINEERING.md) in the spec. For each part, provide a unique `ref`, `page`, `libraryUuid`, `uuid`, local `bounds` and local `pins`. Bounds are ordered as `[minX, minY, maxX, maxY]`. Each pin carries `number` and `name` strings, `x` and `y` coordinates and optional Boolean `nc`. Use `subPart` for a selected unit. Physical pin numbering must be unique within the symbol. A matching symbol and footprint UUID from reviewed device evidence are checked during verification.

Use native EasyEDA schematic coordinates, including fractional offsets. Existing pin coordinates are absolute. For new symbols the planner negates local X when `mirror` is true, rotates by zero, 90, 180 or 270 degrees in coordinate space, then translates by the placement origin. A positive quarter turn maps (x, y) to (−y, x). Check this convention against the installed editor on a disposable project before relying on placement. Any difference in actual pin positions requires a new review.

## Placement and routing limits

- Supply both `x` and `y` for a fixed origin or omit both for automatic placement. Fixed parts get priority. Automatic placement searches up to 100 grid intervals from the sheet center, first existing component or origin. The optional positive integer `grid` defaults to 10. Explicit sheet `bounds` constrain the search when available. Without them, page margins need visual review.
- The router checks straight segments against component bounds, unrelated pins, wires, markers and obstacle rectangles such as existing text. It permits contact at a requested pin and a matching explicit wire vertex. It avoids crossings and implicit junctions. A turn costs three grid intervals in addition to path length.
- Each connection is routed in request order. The search tries obstacle offsets and pin coordinates with a limit of 30,000 directional states per connection. Very tight channels, pins inside their symbol bounds and routes requiring earlier wires to change may fail. A failure returns no candidate. Existing components and wires stay in place. To try another layout, change the proposed origins, grid or routing order and regenerate the whole plan.
- The static SVG pairs each original sheet with its proposal at the same scale. Green indicates additions. Rectangles represent bounds and dots mark pins. Hover over pins or wire segments for identifiers. Review the numbered endpoints and paths in the JSON as well. Text extents for newly created labels and the appearance of an actual library symbol require editor review.

## Reading the result

`verified` means the checked geometry and pin assignments match the planned changes. The verifier regenerates the plan from its input, checks sheet identities and unrelated objects, and compares wire segments by exact net and geometry. A group merge at a reviewed contact can pass when every segment and vertex survives. A missing vertex, moved component, changed unrelated net or swapped TX and RX assignment fails. Missing required evidence or a stale plan gives `incomplete`.

Run electrical checks separately. Use the project workflow to review ports, flags, new pages, ERC differences and transfer to an original. A circuit geometry plan alone cannot authorize an edit. These synthetic tests do not establish compatibility with any particular live editor version.
