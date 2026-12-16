<#
.SYNOPSIS
  Checks the kicad-pilot plugin settings: the Agentic Plugins checkout and KiCad 10 Python.

.DESCRIPTION
  Takes each setting from, in order: -CheckoutDir / -KicadPython; CLAUDE_PLUGIN_OPTION_CHECKOUT_DIR /
  CLAUDE_PLUGIN_OPTION_KICAD_PYTHON (Claude Code sets these for plugin hooks only); the saved plugin settings
  (pluginConfigs."kicad-pilot@<marketplace>".options in the Claude Code settings.json).
  -Hook   quick file checks only; prints nothing when all is well, else one JSON systemMessage.
  -Full   also imports pcbnew and starts both MCP servers to count their tools.
  Read-only: it never changes files or settings.
#>
param(
    [string]$CheckoutDir = $env:CLAUDE_PLUGIN_OPTION_CHECKOUT_DIR,
    [string]$KicadPython = $env:CLAUDE_PLUGIN_OPTION_KICAD_PYTHON,
    [switch]$Hook,
    [switch]$Full
)
# 'Continue': in Windows PowerShell 5.1 a native program's stderr would otherwise abort the script.
$ErrorActionPreference = 'Continue'
$results = New-Object System.Collections.Generic.List[object]

function Add-Check([string]$Name, [bool]$Ok, [string]$Detail, [string]$Fix) {
    $results.Add([pscustomobject]@{ Name = $Name; Ok = $Ok; Detail = $Detail; Fix = $Fix })
}

# Run a program and return its last output line as plain text (stderr included, no PowerShell error block).
function Get-LastLine {
    param([string]$Exe, [string[]]$Arguments)
    $lines = & $Exe @Arguments 2>&1 | ForEach-Object { "$_".Trim() } | Where-Object { $_ }
    return [string](@($lines) | Select-Object -Last 1)
}

function Clean([string]$p) {
    if ($null -eq $p) { return '' }
    $p = $p.Trim().Trim('"')
    if ($p -like '*${*') { return '' }  # an unexpanded placeholder counts as not set
    return $p
}

# Saved plugin settings, for runs that get neither parameters nor environment (e.g. from a command).
function Get-SavedOption([string]$Key) {
    $dir = if ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $env:USERPROFILE '.claude' }
    foreach ($file in @((Join-Path $dir 'settings.json'), (Join-Path $dir 'settings.local.json'))) {
        if (-not (Test-Path -LiteralPath $file)) { continue }
        try { $cfg = Get-Content -LiteralPath $file -Raw -Encoding UTF8 | ConvertFrom-Json } catch { continue }
        if ($null -eq $cfg.pluginConfigs) { continue }
        foreach ($prop in $cfg.pluginConfigs.PSObject.Properties) {
            if ($prop.Name -notlike 'kicad-pilot@*') { continue }
            $value = Clean ([string]$prop.Value.options.$Key)
            if ($value) { return $value }
        }
    }
    return ''
}

$CheckoutDir = Clean $CheckoutDir
$KicadPython = Clean $KicadPython
if (-not $CheckoutDir) { $CheckoutDir = Get-SavedOption 'checkout_dir' }
if (-not $KicadPython) { $KicadPython = Get-SavedOption 'kicad_python' }
$settingsHint = 'set it in Claude > Plugins > KiCad Pilot > Settings, or run: claude plugin configure kicad-pilot@agentic-plugins'

# --- Checkout ---------------------------------------------------------------------------------------
$venvPy = $null
if (-not $CheckoutDir) {
    Add-Check 'Agentic Plugins checkout' $false 'not set' $settingsHint
} elseif (-not (Test-Path -LiteralPath $CheckoutDir -PathType Container)) {
    Add-Check 'Agentic Plugins checkout' $false "folder not found: $CheckoutDir" $settingsHint
} else {
    $pilot = Join-Path $CheckoutDir 'kicad-pilot\mcp_server.py'
    $toolkit = Join-Path $CheckoutDir 'kicad-toolkit\adapters\mcp_server.py'
    $venvPy = Join-Path $CheckoutDir 'kicad-pilot\.venv\Scripts\python.exe'
    $isCheckout = (Test-Path -LiteralPath $pilot) -and (Test-Path -LiteralPath $toolkit)
    Add-Check 'Agentic Plugins checkout' $isCheckout $CheckoutDir `
        'pick the folder that contains kicad-pilot and kicad-toolkit (the repository root, not a subfolder)'
    if ($isCheckout) {
        $hasVenv = Test-Path -LiteralPath $venvPy
        Add-Check 'kicad-pilot Python environment' $hasVenv 'kicad-pilot\.venv\Scripts\python.exe' `
            'run kicad-pilot\install.ps1 in the checkout'
        if (-not $hasVenv) { $venvPy = $null }
    } else { $venvPy = $null }
}

# --- KiCad Python -----------------------------------------------------------------------------------
$kicadOk = $false
if (-not $KicadPython) {
    Add-Check 'KiCad 10 Python' $false 'not set' $settingsHint
} elseif (-not (Test-Path -LiteralPath $KicadPython -PathType Leaf)) {
    Add-Check 'KiCad 10 Python' $false "file not found: $KicadPython" "point it at KiCad 10's bin\python.exe; $settingsHint"
} else {
    $kicadOk = $true
    Add-Check 'KiCad 10 Python' $true $KicadPython ''
}

# --- Full checks (slower: start interpreters and servers) -----------------------------------------
if ($Full) {
    if ($venvPy) {
        $out = Get-LastLine $venvPy @('-c', 'import mcp, sys; print(sys.version.split()[0])')
        Add-Check 'kicad-pilot environment has the MCP SDK' ($LASTEXITCODE -eq 0) "Python $out" `
            'run kicad-pilot\install.ps1 again'
    }
    if ($kicadOk) {
        $ver = Get-LastLine $KicadPython @('-c', 'import pcbnew; print(pcbnew.Version())')
        $is10 = ($LASTEXITCODE -eq 0) -and ($ver -match '^\(?10\.')
        Add-Check 'KiCad Python imports pcbnew 10.x' $is10 "pcbnew $ver" `
            "this is not KiCad 10's Python; $settingsHint"
    }
    if ($venvPy) {
        $probe = Join-Path $PSScriptRoot 'mcp_probe.py'
        $env:KICAD_PYTHON = $KicadPython
        $env:KICAD_PILOT_PYTHON = $venvPy
        foreach ($srv in @(
                @{ Name = 'kicad-pilot'; Args = @((Join-Path $CheckoutDir 'kicad-pilot\mcp_server.py')) },
                @{ Name = 'kicad-toolkit'; Args = @('-B', (Join-Path $CheckoutDir 'kicad-toolkit\adapters\mcp_server.py')) })) {
            $n = Get-LastLine $venvPy (@('-I', $probe, $venvPy) + $srv.Args)
            $ok = ($LASTEXITCODE -eq 0) -and ($n -match '^\d+$') -and ([int]$n -gt 0)
            $detail = if ($ok) { "$n tools" } else { "did not start: $n" }
            Add-Check "MCP server $($srv.Name) starts" $ok $detail 'run kicad-pilot\install.ps1 again, then /reload-plugins'
        }
    }
}

# --- Report -----------------------------------------------------------------------------------------
$failed = @($results | Where-Object { -not $_.Ok })
if ($Hook) {
    if ($failed.Count -gt 0) {
        $msg = 'KiCad Pilot plugin setup: ' + (($failed | ForEach-Object { "$($_.Name) - $($_.Detail); $($_.Fix)" }) -join ' | ') +
            '. Run /kicad-pilot:check-setup for details.'
        @{ systemMessage = $msg } | ConvertTo-Json -Compress
    }
    exit 0
}
foreach ($r in $results) {
    $mark = if ($r.Ok) { '[OK]  ' } else { '[FAIL]' }
    Write-Output "$mark $($r.Name): $($r.Detail)"
    if (-not $r.Ok -and $r.Fix) { Write-Output "       fix: $($r.Fix)" }
}
if ($failed.Count -gt 0) { Write-Output "$($failed.Count) check(s) failed."; exit 1 }
Write-Output 'All checks passed.'
exit 0
