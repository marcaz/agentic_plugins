# Windows verification and follow-up

Tested with KiCad 10.0.8 on Windows. The private fixture and all generated projects stay outside Git. These results measure the tooling. A passing copy still needs electrical and manufacturing review.

## Repair and placement

| Test on a copy | Before | After | Other checks |
| --- | ---: | ---: | --- |
| RP2350B, first proposal | 14 opens | 13 opens | Same output geometry on two runs. No new vias. |
| RP2350B, repeated planning | 14 opens | 8 opens | 268 DRC findings and zero parity findings before and after. Two more vias and 23.011027 mm more copper. |
| RP2350B, larger budget | 14 opens | 7 opens | 268 DRC findings and zero parity findings before and after. Six more vias and 30.009409 mm more copper. |
| Mixer, injected gap | 1 open | 0 opens | 116 to 115 DRC findings, 115 inherited parity findings |
| PIC programmer, injected gap | 1 open | 0 opens | Two DRC findings cleared. Zero parity findings. |
| StickHub, injected gap | 1 open | 0 opens | Two DRC findings cleared. Zero parity findings. |
| CM5 MINIMA 3, injected gap | 1 open | 0 opens | 178 to 176 DRC findings, five inherited parity findings |
| Placement and reconnect | 1 open | 0 opens | Side, orientation and locked geometry preserved |
| Placement and shortening | 24 mm | 15 mm | Same-side translation and one straight lead |

The RP2350B search started from the unchanged, already routed baseline. The first run used one candidate. Repeated planning used the opens objective, at most 14 rounds, three proposals per round and the default total growth limits of 25 mm and two vias. Each accepted step became the input for the next search. No fixture-specific route or coordinates were supplied.

The larger-budget run started again from the original project and allowed 60 mm and six vias. Seven changes passed. Three alternatives failed connectivity checks. No supported proposal remained in the eighth round. This is a partial repair. Verify signal pairing, power routing and return paths before adopting any geometry.

Each of the four passing demo gap tests repeated twice and checked for restoration of copper coverage and deterministic plans. They measure recovery of an injected defect. The RP2350B has pre-existing opens. CM5 was rerun separately after handling KiCad's missing-font notice. New DRC findings still cause rejection.

For the live test, a separate mixer project with a one-millimetre gap was opened in the PCB editor. The generated plan added one straight segment. IPC readback showed 578 tracks, up from 577, with zero opens. Rollback removed the new item and restored the exact editor serialization hash. This test covers straight additions and receipt rollback. It does not exercise live via creation, interactive Undo or manual changes during the commit.

## Reproduce the disposable test

From `kicad-toolkit`, set `$engine` as in the [setup instructions](../README.md). Generate a fresh test folder and open the disposable PCB in KiCad's PCB Editor with the IPC API enabled. Save it before generating the review if KiCad upgrades the board.

```powershell
$f = & $engine -B -m benchmarks.live_fixture | ConvertFrom-Json
$f.source
```

Once that file is open, generate the reviewed copy. Check that the plan closes one open with the intended one-millimetre segment and has a review hash.

```powershell
& $engine -B .\toolkit.py optimize_board $f.source --constraints $f.constraints --out $f.out |
    Set-Content -Encoding UTF8 $f.review
Get-Content $f.review -Raw | ConvertFrom-Json
```

Only with authorization for both operations on this disposable editor, run the following without intervening edits. Check for verified apply and verified rollback. If either fails, inspect the editor and receipt using the [recovery instructions](live-and-mcp.md).

```powershell
$applied = & $engine -B .\toolkit.py apply_candidate $f.source --constraints $f.constraints --plans $f.review --confirm | ConvertFrom-Json
$applied
if ($applied.status -eq 'applied' -and $applied.verified) {
    & $engine -B .\toolkit.py rollback_candidate $f.source --receipt $applied.receipt --confirm
}
```

## Performance

Run `& $engine -B -m benchmarks.profile_geometry $board` from the toolkit directory. The microbenchmark alternates spatial index queries with a vectorized linear scan and compares every returned feature. On the RP2350B routing view, five repetitions of 256 point queries took median 11.73 ms indexed and 24.58 ms linear. Index and geometry construction took 355 ms separately. The measured 2.09× query speedup excludes board loading, construction, routing and KiCad checks.

## Priorities for the next release

1. Increase repair coverage on dense, blocked nets. Track rejection causes and test different via and bend costs against the same starting boards. Include differential-pair and length constraints before accepting those nets unattended.
2. Add placement tests for components with multiple routed leads and measure the cost of reconnecting all affected nets. Keep complex moves outside automatic scope until those tests pass.
3. Profile full searches across fixed hardware and KiCad versions. Measure refill, parity and serialization individually before changing the validation path.
4. Keep Pilot development on the local fork. Publish and switch the subtree to a pinned submodule only after separate authorization and a clean-install test.
