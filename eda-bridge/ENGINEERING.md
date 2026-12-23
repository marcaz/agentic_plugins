# From a functional request to a circuit specification

The engineering agent gathers evidence and makes the design choices. The Python checks in [engineering.py](engineering.py) compare the supplied records, reproduce arithmetic and resolve intended connections. They cannot authenticate a datasheet, determine whether every operating condition has been considered or confirm inventory. A verified result covers the checks below. It grants no permission to edit.

## Start with the project

1. Read the current schematic snapshot and netlist. Identify the target project, board, parent schematic and pages. Check coverage, existing part numbers, supplies, unused functions, labels, pin direction, locked items and naming conventions. Preserve existing components and project rules. Keep evidence, private snapshots and candidate JSON outside this repository.
2. Restate the request in terms of operating ranges, interfaces, loads, timing, power, environmental limits and constraints on sourcing or assembly. Separate confirmed requirements from assumptions. Ask only about unresolved choices that affect function, safety or compatibility. List those in `unresolved` and continue independent analysis while they are open.
3. For a CAN interface, establish whether a controller already exists, which TX/RX pins and voltage domains are usable, and which transceivers and support parts the project already uses. Check the connector, bus type and speed, standby control, transient environment and any isolation boundary. Check existing termination and intended bus position before asking whether the board should provide termination. Derive the part list, protection, bypassing, bias and termination from the verified application guidance. Record every intended pin and net.
4. Read the manufacturer's current ordering table, recommended operating conditions, pin table, package drawing, land pattern and relevant errata. Cite each critical choice with URL, revision and page or table. Check worst-case conditions, tolerances, derating and margins. Keep absolute maximum ratings separate from permitted operating ranges.
5. Find candidates, verify each identity and footprint, then rank electrically suitable parts. Report the alternatives excluded and why. Submit the proposed parts, calculations, sources, explicit edges and remaining uncertainty for review.

## Library evidence

Run these commands from the plugin directory with private files outside the checkout. The first two commands use the live library. The remaining commands read local files.

```powershell
python eda_client.py device-search "exact order code"
python eda_client.py device-check $selection --live --out $observations
python eda_client.py device-check $device
python eda_client.py device-rank $alternatives
python eda_client.py circuit-spec $spec --snapshot $snapshot
```

Use the `device` field of the observations report as the standalone device file. The alternatives file contains `requirements` and `candidates` arrays. The selection file needs the device UUID and library UUID to collect observations. Complete the other evidence fields before expecting a verified result.

`search(rpc, query)` accepts a keyword, a single LCSC C code or a list of C codes. It returns unranked `candidates`. A successful lookup can return zero matches. Even an exact C-code search can have several matches. Match the manufacturer order code including suffixes independently.

`inspect_device(rpc, device)` calls `lib_Device.get`, follows the primary library bindings and probes `lib_Symbol.getGeometry` for every subpart and `lib_Footprint.getGeometry` for the associated footprint. It discards previously supplied observations before fetching new ones. Missing APIs or geometry leave evidence incomplete. Obtain equivalent independent observations on an authorized disposable fixture if possible. Never infer physical geometry from a search result. For alternatives with a different primary footprint, verify a separate device with that binding before planning placement. Conflicting primary records, a name-only association or an unresolved choice cannot pass. The footprint read uses the same resolver as `footprint-inspect` and reports its `candidates` and `resolved` source under `footprintRead`. A candidate lookup that times out or fails leaves the result unresolved and the evidence incomplete. It is never treated as a missing footprint.

`check_device(device)` checks the same evidence offline. Use the returned `device` for each corresponding part. The synthetic [device and spec fixtures](tests/test_engineering.py) are executable examples. Their names, URLs, numbers and prices are invented test data.

| Record | Contents |
| --- | --- |
| Device | `uuid`, `libraryUuid`, `manufacturer`, exact `orderCode`, `package` and optional `lcscId` |
| `datasheet` | Same manufacturer, order code and package, plus `url`, `revision`, `locator` for the relevant pages or tables, `pins` and operating `limits` |
| Each datasheet pin | Exact string `number` and `name`, `role` of `power`, `signal`, `nc` or `ep`, and `unit` for split symbols. Specify `padCount` when more than one land shares the number. For an exposed pad, specify the required `net` for the circuit. |
| `footprintReview` | Reviewed `uuid`, `libraryUuid`, `package` and complete `pads`. Independently derive each `padNumber`, `x`, `y`, `width`, `height` and `rotation` from the package land pattern in the same orientation and anchor frame as the library. |
| `item` | Observed [ILIB_DeviceItem](api_docs/types/ILIB_DeviceItem.md) with manufacturer, manufacturerId, association and subPartNames. Use an empty list for a single unit. |
| `symbols` and `footprint` | Array of [symbol geometries](api_docs/types/ILIB_SymbolGeometry.md) and one [footprint geometry](api_docs/types/ILIB_FootprintGeometry.md), each augmented with the queried `libraryUuid`. Retain unique pad IDs even when numbers repeat. |

The symbol API reports units of 10 mil. Footprint pads use mil. Rotation is in degrees. Compare exact numbers in the correct frame. Review pad shape, plating, drill, mask, paste and manufacturing constraints separately. Ambiguous aliases, repeated physical pin numbers across units, unnumbered mechanical pads and remapped pad numbers need additional review. The checker supports exact numbered mappings only.

## Screen and rank candidates

Call `rank_candidates(requirements, candidates)` for a single function. Each requirement and matching `datasheet.limits` entry contains a parameter `name`, numeric `min` and `max`, `unit` and `conditions`. Match units and conditions exactly. Include references to the original tables in the datasheet locator. The whole requested interval must fit within one matching operating range.

Each candidate contains `device`, Boolean `inProject`, integer `newBomLines` and an optional `quote`. Record supplier (`LCSC` or `JLCPCB`), `id`, exact `orderCode`, source `url`, timezone-aware ISO 8601 `timestamp`, `stock`, pricing `quantity`, unit `price` and `currency`. Use a consistent build quantity and compare the distinct BOM lines added to the existing design. Confirm actual stock, assembly eligibility and pricing again before procurement.

Only candidates passing device and range checks enter the ranking. Prefer project reuse, then a matching quote with sufficient reported stock, then fewer new BOM lines. Preserve input order for ties. A quote describes its recorded time only. Missing or inadequate stock evidence receives `unknown`. Neither price nor reuse overrides a failed electrical check.

## Validate a specification

`validate_spec(spec, snapshot=None)` accepts the following JSON fields.

- `parts` holds each new `ref`, page ID `page`, device `uuid` and `libraryUuid`, checked `device`, local `bounds` from fullBBox in minX, minY, maxX, maxY order and local `pins` with `number`, `name`, `x`, `y` and `nc` (defaults to false). Keep coordinates integral for planning. For split symbols use separate reference keys, one shared `physicalRef` and the matching `subPart` for each unit. Validate every unit before proceeding. Confirm physical grouping independently before any placement.
- `existing` can supply known endpoint records with `page`, `ref` and `pins` containing `number`, `nc` and exact `net` for standalone checks. A supplied snapshot takes precedence and must report complete coverage for the project and its pages. An empty string represents a confirmed unassigned net.
- Record a connection for each new non-NC pin. Where the datasheet permits a pin to float, record `unusedReason` on that local pin with the supporting reference. Exposed pads still require an explicit net.
- `connections` holds page-local edges such as `{"page":"sheet","net":"IN","from":"J1.1","to":"U1.1"}`. Use exact identifiers. Verify inter-sheet scope separately.
- `requirements` lists operating ranges as above with a `ref` for each physical part. Set `unresolved` to an empty list only after resolving critical questions.
- `calculations` records each formula, named numeric inputs, conditions, tolerance treatment, output unit, result, comparison, limit and margin. Supply worst-case input values in consistent units. Document the input units and source of each limit alongside the calculation. Arithmetic supports parentheses and `+ - * /`. The checker recomputes the result and signed headroom. It cannot verify the chosen model, units or assumptions.

For example, the following synthetic power check has 0.1 W of headroom under the stated assumptions.

```json
{
  "formula": "v * i",
  "inputs": {"v": 4, "i": 0.1},
  "conditions": "maximum supply (V) and current (A)",
  "tolerance": "both maxima include tolerance",
  "unit": "W", "result": 0.4,
  "comparison": "<=", "limit": 0.5, "margin": 0.1
}
```

A discrepancy yields `failed`. Missing evidence yields `incomplete`. Resolve both before relying on the result. Review every unused pin, required supporting circuit and net scope. Compare the eventual plan with fresh observations on a disposable copy, run electrical checks and verify actual pin membership independently. Limit any subsequent changes to the reviewed scope and require explicit authorization.
