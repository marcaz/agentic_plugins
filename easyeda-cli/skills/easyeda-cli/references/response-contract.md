# Response contract

## Envelope

Every `easyeda-pro` command prints one JSON envelope on stdout:

```json
{ "ok": true,  "value": <result>, "logs": [...], "durationMs": 812 }
{ "ok": false, "error": { "code": "TIMEOUT", "message": "..." } }
```

Earlier lines of stdout can be noise; the wrapper takes the first `{` from which the rest parses
as JSON. No envelope at all (spawn error, crash, ENAMETOOLONG) is exit 3.

## Levels of failure

| Level | Signal | Wrapper exit | Typical cause |
|---|---|---|---|
| Spawn / transport | no envelope | 3 | client not installed or not running, bad path, timeout |
| CLI | `ok:false` | 1 | bad session id, syntax error in invoke code, bridge timeout |
| Business | `ok:true`, `value.ok:false` or `value.error` or no value | 2 | DRC failed, part not found, rename refused, barrier timeout |
| Usage | wrapper arguments | 4 | missing snippet, bad JSON in `--args` |

## Snippet result shape

```json
{ "ok": false, "error": { "code": "PARTIAL", "message": "2 of 5 parts failed" }, "placed": [...], "failed": [...] }
```

Snippets keep partial results in failures: read `failed`, `violations`, `warnings` and fix only those.

Common codes: `PARAM_REQUIRED`, `PARAM_INVALID`, `NOT_FOUND`, `DEVICE_NOT_FOUND`, `PIN_NOT_FOUND`,
`PIN_AMBIGUOUS` (use the pin number), `PARTIAL`, `BARRIER_UNAVAILABLE`, `BARRIER_TIMEOUT`,
`SCHEMATIC_NAME_DUPLICATE`, `WIRE_CROSSES_BODY`, `SCH_CHECK_FAILED`, `PCB_CHECK_FAILED`,
`ROUTE_NOT_COMPLETED`, `EXISTS` (file already on disk), `NOT_CONFIRMED` (order URL without a chat yes).

## Evidence

`<workdir>/.easyeda-cli/evidence/NNN-<step>.json` holds `{step, at, ok, stage, error, value, logs}`.
`report.mjs` reads the newest file per step. A check is stale when a design edit (place, connect,
route, pour, track...) has a higher number than the newest check; the report then fails its gate.
Re-run the check instead of quoting an old result.

## Format validation

`node eda.mjs validate --file board.epro2` runs `format validate`; a pass needs `value.ok` and no
`value.problems`. `doc format` describes the file format.
