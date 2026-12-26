param(
    [switch]$Strict,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$PassThruArgs = @()
)

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
} catch [System.IO.IOException] {
    # Ignore when stdout/console handle is redirected or unavailable.
}
$OutputEncoding = [System.Text.UTF8Encoding]::new()
$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$pythonExe = Join-Path $repoRoot "python\python.exe"
$patchPy = Join-Path $repoRoot "tools\apply-patches.py"

if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "Embedded Python not found at: $pythonExe"
}

if (-not (Test-Path -LiteralPath $patchPy)) {
    throw "Patch script not found at: $patchPy"
}

$patchArgs = @($PassThruArgs | Where-Object { $null -ne $_ })
if ($Strict -and ($patchArgs -cnotcontains "--strict")) {
    $patchArgs += "--strict"
}

$reportPath = "python\.patches_report.json"
for ($i = 0; $i -lt $patchArgs.Count; $i++) {
    $arg = $patchArgs[$i]
    if ($arg -ceq "--report") {
        if ($i + 1 -lt $patchArgs.Count -and -not $patchArgs[$i + 1].StartsWith("-")) {
            $reportPath = $patchArgs[$i + 1]
        }
    } elseif ($arg.StartsWith("--report=", [System.StringComparison]::Ordinal)) {
        $customReport = $arg.Substring(9)
        if ($customReport) {
            $reportPath = $customReport
        }
    }
}

Write-Host "Running Python patch tool..." -ForegroundColor Cyan
$prevErrorActionPreference = $ErrorActionPreference
try {
    # Windows PowerShell 5.1 turns native stderr lines into ErrorRecords when
    # output is redirected with 2>&1 while $ErrorActionPreference is "Stop".
    $ErrorActionPreference = "Continue"
    & $pythonExe $patchPy @patchArgs
    $exitCode = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevErrorActionPreference
}

$isCheckOnly = ($patchArgs -ccontains "--check") -or ($patchArgs -ccontains "--dry-run")
$isStrict = $Strict -or ($patchArgs -ccontains "--strict")

if ($exitCode -eq 0) {
    Write-Host "[OK] Windows patches applied or verified successfully." -ForegroundColor Green
    exit 0
}
elseif ($exitCode -eq 2 -and -not $isStrict) {
    Write-Host ""
    Write-Host "[WARN] Some non-critical patches could not be applied due to upstream changes." -ForegroundColor Yellow
    Write-Host "  The SearXNG server will run, but some optional features or tweaks may be inactive." -ForegroundColor Yellow
    if (-not $isCheckOnly) {
        Write-Host "  Check diagnostic report at: $reportPath" -ForegroundColor Yellow
    }
    Write-Host "  To diagnose, run: .\python\python.exe tools\apply-patches.py --check" -ForegroundColor Yellow
    exit 0
}
else {
    Write-Host ""
    if ($exitCode -eq 64) {
        Write-Host "[ERROR] Invalid arguments passed to apply-patches.py (exit code: $exitCode)." -ForegroundColor Red
    } elseif ($isStrict) {
        Write-Host "[ERROR] Windows patch verification failed under --strict (exit code: $exitCode)." -ForegroundColor Red
    } else {
        Write-Host "[ERROR] Critical Windows patch failure detected (exit code: $exitCode)." -ForegroundColor Red
        Write-Host "  Upstream SearXNG code has likely undergone breaking changes." -ForegroundColor Red
    }
    if (-not $isCheckOnly -and $exitCode -ne 64) {
        Write-Host "  Detailed failure analysis saved to: $reportPath" -ForegroundColor Red
    }
    Write-Host "  To inspect failure details, run:" -ForegroundColor Yellow
    Write-Host "    .\python\python.exe tools\apply-patches.py --check" -ForegroundColor Yellow
    Write-Host "  To roll back files to their pre-patch state, run:" -ForegroundColor Yellow
    Write-Host "    .\python\python.exe tools\apply-patches.py --rollback" -ForegroundColor Yellow
    throw "Python patch tool failed with exit code $exitCode"
}
