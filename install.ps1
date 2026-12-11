Param(
    [switch]$WithRouter,
    [switch]$McpOnly
)

$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host "==> Installing KiCad Pilot from: $RepoDir"

# 1. Create virtualenv
$VenvDir = Join-Path $RepoDir ".venv"
if (-not (Test-Path $VenvDir)) {
    Write-Host "==> Creating Python virtualenv (.venv)..."
    python -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "python -m venv failed (exit $LASTEXITCODE)" }
}
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path $VenvPy)) { throw "Virtualenv is broken (no $VenvPy). Delete $VenvDir and re-run." }

# Repair a venv whose creation was interrupted before pip was bootstrapped
# (find_spec writes nothing to stderr, which PS 5.1 would turn into a terminating error)
& $VenvPy -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('pip') else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host "==> pip missing from .venv; bootstrapping with ensurepip..."
    & $VenvPy -m ensurepip --upgrade
    if ($LASTEXITCODE -ne 0) { throw "ensurepip failed. Delete $VenvDir and re-run." }
}
& $VenvPy -m pip install --upgrade pip | Out-Null
if ($LASTEXITCODE -ne 0) { throw "pip self-upgrade failed (exit $LASTEXITCODE)" }
Write-Host "==> Installing Python dependencies..."
& $VenvPy -m pip install -r (Join-Path $RepoDir "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "pip install -r requirements.txt failed (exit $LASTEXITCODE)" }

# 2. Verify MCP server
& $VenvPy -c "import sys; sys.path.insert(0, r'$RepoDir'); import mcp_server; from tools import ALL_TOOLS; print(f'    Loaded kicad-pilot MCP server ({len(ALL_TOOLS)} tools)')"
if ($LASTEXITCODE -ne 0) { throw "MCP server failed to import; see traceback above" }

# 3. Write ~/.kicad-pilot/config.json
$CfgDir = Join-Path $env:USERPROFILE ".kicad-pilot"
New-Item -ItemType Directory -Force -Path $CfgDir | Out-Null
# Write UTF-8 *without* BOM: PS 5.1's -Encoding UTF8 adds a BOM that Python's json.load rejects.
$CfgJson = @{ install_dir = $RepoDir; python = $VenvPy } | ConvertTo-Json
[System.IO.File]::WriteAllText((Join-Path $CfgDir "config.json"), $CfgJson, (New-Object System.Text.UTF8Encoding $false))

# 4. Install docked AI Chat plugin into KiCad 10.0 / 9.0 scripting/plugins
if (-not $McpOnly) {
    $PluginSrc = Join-Path $RepoDir "plugin\kicad_ai_chat_plugin.py"
    $DocsDir = [Environment]::GetFolderPath("MyDocuments")
    $InstalledAny = $false
    foreach ($ver in @("10.0", "9.0")) {
        $KicadVerDir = Join-Path $DocsDir "KiCad\$ver"
        if (Test-Path $KicadVerDir) {
            $DestDir = Join-Path $KicadVerDir "scripting\plugins"
            New-Item -ItemType Directory -Force -Path $DestDir | Out-Null
            Copy-Item $PluginSrc (Join-Path $DestDir "kicad_ai_chat_plugin.py") -Force
            Write-Host "==> Installed docked 'AI Chat' plugin -> $DestDir\kicad_ai_chat_plugin.py"
            $InstalledAny = $true
        }
    }
    if (-not $InstalledAny) {
        Write-Host "NOTE: Copy $PluginSrc into Documents\KiCad\10.0\scripting\plugins\ manually."
    }
}

# 5. Optional KiCadRoutingTools
if ($WithRouter) {
    $VendorDir = Join-Path $RepoDir "vendor"
    $KrtDir = Join-Path $VendorDir "KiCadRoutingTools"
    $LockFile = Join-Path $RepoDir "router.lock"
    $Lock = @{}
    foreach ($line in Get-Content $LockFile) {
        if ($line -match '^\s*(KRT_[A-Z_]+)=(.*)$') { $Lock[$Matches[1]] = $Matches[2].Trim() }
    }
    $KrtRepo = if ($env:KRT_REPO) { $env:KRT_REPO } else { $Lock["KRT_REPO"] }
    $KrtCommit = if ($env:KRT_COMMIT) { $env:KRT_COMMIT } else { $Lock["KRT_COMMIT"] }
    if ($KrtCommit -cnotmatch '^[0-9a-f]{40}$') {
        throw "router.lock must pin KRT_COMMIT to a full 40-char commit SHA (got: '$KrtCommit'). Refusing to install an unpinned KiCadRoutingTools."
    }

    function Invoke-Git { & git @args; if ($LASTEXITCODE -ne 0) { throw "git $($args -join ' ') failed ($LASTEXITCODE)" } }

    New-Item -ItemType Directory -Force -Path $VendorDir | Out-Null
    if (-not (Test-Path (Join-Path $KrtDir ".git"))) {
        if (Test-Path $KrtDir) { throw "$KrtDir exists but is not a git checkout; remove it and re-run." }
        Invoke-Git init -q $KrtDir
    }
    # -q keeps stderr empty on a fresh repo (no HEAD), so EAP=Stop in Windows PowerShell 5.1 won't trip.
    $Head = (& git -C $KrtDir rev-parse -q --verify HEAD)
    if ($Head -ne $KrtCommit) {
        if (& git -C $KrtDir status --porcelain --untracked-files=no) {
            throw "$KrtDir has local modifications; refusing to switch it to the pinned commit."
        }
        Write-Host "==> Fetching KiCadRoutingTools @ $($KrtCommit.Substring(0,12)) (pinned in router.lock)..."
        Invoke-Git -C $KrtDir fetch -q --depth 1 $KrtRepo $KrtCommit
        Invoke-Git -C $KrtDir -c advice.detachedHead=false checkout -q --detach FETCH_HEAD
    }
    if ((& git -C $KrtDir rev-parse HEAD) -ne $KrtCommit) {
        throw "KiCadRoutingTools checkout does not match pinned commit $KrtCommit."
    }
    Write-Host "==> KiCadRoutingTools pinned at $KrtCommit"

    $KrtReq = Join-Path $KrtDir "requirements.txt"
    if (Test-Path $KrtReq) {
        & $VenvPy -m pip install -r $KrtReq
        if ($LASTEXITCODE -ne 0) { throw "pip install -r $KrtReq failed (exit $LASTEXITCODE)" }
    }
    # Native grid_router module: build_router.py downloads a matching prebuilt .pyd or,
    # failing that, builds from source with cargo, and places it in rust_router\.
    Write-Host "==> Building KiCadRoutingTools Rust router (grid_router)..."
    Push-Location $KrtDir
    try { & $VenvPy build_router.py } finally { Pop-Location }
    if ($LASTEXITCODE -ne 0) {
        throw "build_router.py failed (exit $LASTEXITCODE). Install Rust from https://rustup.rs and re-run with -WithRouter."
    }
}

Write-Host ""
Write-Host "KiCad Pilot is ready! Enable KiCad API in Preferences -> Plugins, then launch 'AI Chat' from Tools -> External Plugins."
