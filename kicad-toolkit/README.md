# KiCad repair toolkit

Inspect an existing KiCad 10 project, generate scoped repair alternatives, and run each candidate against a disposable copy. The offline workflow reads a saved PCB and exports a passing project to a new directory for review. Live application is a separate, explicitly authorized operation.

## Windows setup

Install KiCad 10 with its bundled Python 3.11 and CLI. Use the same KiCad release for both. The examples run from this directory in PowerShell.

```powershell
$engine = 'C:\Program Files\KiCad\10.0\bin\python.exe'
& $engine -B .\toolkit.py doctor
```

The engine uses KiCad's `pcbnew` and needs NumPy and Shapely 2.x in **KiCad Python**. If NumPy or Shapely is missing, install the missing packages for that interpreter. For example, with pip available:

```powershell
& $engine -B -m pip install --user numpy 'shapely>=2,<3'
& $engine -B .\toolkit.py doctor
```

Set `KICAD_CLI` to an absolute executable path if `kicad-cli.exe` is outside the engine's directory. The offline engine does not require Pilot, MCP or KiCadRoutingTools. For Python imports outside the CLI, put this directory on `sys.path` and use the same interpreter. [Pilot and MCP setup](docs/live-and-mcp.md)

## Offline workflow

Start with a saved, self-contained project. Keep the same-stem `.kicad_pcb`, `.kicad_pro`, and `.kicad_sch` together with any custom rules, child sheets and project-local libraries. Store constraints and reports separately from the project. Set exact net names, allowed copper layers, and budgets before generating candidates.

```powershell
$work = Join-Path ([System.IO.Path]::GetTempPath()) ("kicad-review-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $work | Out-Null
$board = (Resolve-Path '..\..\sample-project\sample.kicad_pcb').Path
$limits = Join-Path $work 'constraints.json'
$proposals = Join-Path $work 'proposals.json'

@{
    nets = @('REPAIR_SIGNAL')
    protected_nets = @('GND')
    objective = 'opens'
    max_added_length_mm = 5
    max_added_vias = 0
    max_candidates = 3
} | ConvertTo-Json | Set-Content -Encoding UTF8 $limits

& $engine -B .\toolkit.py inspect_board $board
& $engine -B .\toolkit.py audit_board $board
& $engine -B .\toolkit.py diagnose_net $board --constraints $limits
& $engine -B .\toolkit.py generate_candidates $board --constraints $limits |
    Set-Content -Encoding UTF8 $proposals
& $engine -B .\toolkit.py compare_candidates $board --constraints $limits --plans $proposals --out (Join-Path $work 'candidate')
```

Replace the example board path and net names with values from the project. Run the comparison only when generation returns at least one proposal. Review `status`, the before/after metrics, trial reasons and the selected plan. Open any exported candidate in KiCad and review the actual copper, including nearby pours and the affected signal's return path. Use `validate_candidate` to check a single plan, or `optimize_board` to generate and evaluate in one command. With `max_rounds` greater than one, optimization replans from the first accepted result of each round and applies the length and via budgets across the offline sequence.

For live application, keep the accepted single-round result containing `plan.review_hash` and reuse the exact same constraints. Validate raw proposals before applying them. [Live authorization and rollback](docs/live-and-mcp.md)

## Verification

See the [Windows test results, limitations and priorities](docs/results.md).

```powershell
& $engine -B -m unittest discover -s tests -v
& $engine -B .\toolkit.py run_benchmark
```

The benchmark operates on disposable copies of installed KiCad demo projects. Use a local fixture configuration for private benchmarks and keep their reports local. [CLI, constraints, plan format and benchmark options](docs/cli.md)
