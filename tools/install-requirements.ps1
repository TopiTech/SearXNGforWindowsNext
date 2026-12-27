param(
    [switch]$Dev,
    [switch]$CleanPipCache,
    [switch]$NoUpgradeBootstrap
)

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
} catch [System.IO.IOException] {
}
$OutputEncoding = [System.Text.UTF8Encoding]::new()
$ErrorActionPreference = "Stop"

# Locate embedded Python in workspace
$scriptDir = Split-Path -Parent $PSScriptRoot
$pythonExe = Join-Path $scriptDir "python\python.exe"

Write-Host "Python Dependencies Installer" -ForegroundColor Cyan
Write-Host "==============================" -ForegroundColor Cyan
if ($Dev) {
    Write-Host "Mode: Runtime + Development/Testing (-Dev enabled)" -ForegroundColor Yellow
} else {
    Write-Host "Mode: Runtime Only (Lightweight)" -ForegroundColor Green
}
Write-Host ""

if (-not (Test-Path -LiteralPath $pythonExe)) {
    Write-Host "[ERROR] Embedded Python not found at: $pythonExe" -ForegroundColor Red
    Write-Host ""
    Write-Host "Make sure you have the complete SearXNG for Windows directory with embedded Python." -ForegroundColor Yellow
    exit 1
}

Write-Host "Python: $pythonExe" -ForegroundColor Gray
Write-Host ""

try {
    if ($NoUpgradeBootstrap) {
        Write-Host "Skipping bootstrap upgrade (pip, setuptools, wheel)..." -ForegroundColor Yellow
    } else {
        Write-Host "Upgrading pip, setuptools, wheel..." -ForegroundColor Green
        $prevEap = $ErrorActionPreference
        try {
            $ErrorActionPreference = "Continue"
            & $pythonExe -m pip install --quiet --prefer-binary --upgrade pip setuptools wheel
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($LASTEXITCODE -ne 0) {
            throw "pip upgrade failed with code $LASTEXITCODE"
        }
    }

    $mainReqs = Join-Path $scriptDir "config\requirements.txt"
    $serverReqs = Join-Path $scriptDir "config\requirements-server.upstream.txt"
    $devReqs = Join-Path $scriptDir "config\requirements-dev.txt"

    if (-not (Test-Path -LiteralPath $mainReqs)) {
        throw "Main requirements file not found at: $mainReqs"
    }
    $pipArgs = @("install", "--quiet", "--prefer-binary", "-r", $mainReqs)
    if (Test-Path -LiteralPath $serverReqs) {
        $pipArgs += @("-r", $serverReqs)
    }
    if ($Dev -and (Test-Path -LiteralPath $devReqs)) {
        Write-Host "Including development dependencies ($devReqs)..." -ForegroundColor Yellow
        $pipArgs += @("-r", $devReqs)
    }

    Write-Host "Installing requirements (--prefer-binary)..." -ForegroundColor Green
    $prevEap = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        & $pythonExe -m pip @pipArgs
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to install requirements"
    }

    if ($CleanPipCache) {
        Write-Host "Cleaning pip cache to save disk space..." -ForegroundColor Green
        $prevEap = $ErrorActionPreference
        try {
            $ErrorActionPreference = "Continue"
            & $pythonExe -m pip cache purge --quiet
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[WARN] pip cache purge exited with code $LASTEXITCODE" -ForegroundColor Yellow
        }
    }

    Write-Host ""
    Write-Host "[OK] Installation complete!" -ForegroundColor Green
    Write-Host "Optional AI/semantic-rerank packages: .\python\python.exe -m pip install --prefer-binary -r config\requirements-ai.txt" -ForegroundColor Gray
    Write-Host ""
    Write-Host "Next: Run '.\SearXNG for Windows.bat' to start the server." -ForegroundColor Cyan
    exit 0
}
catch {
    Write-Host ""
    Write-Host "[ERROR] Installation failed: $_" -ForegroundColor Red
    exit 1
}
