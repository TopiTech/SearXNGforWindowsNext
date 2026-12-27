param(
    [switch]$SkipInstall,
    [switch]$NoMutate,
    [switch]$Offline,
    [switch]$RequireLint
)

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
} catch [System.IO.IOException] {
}
$OutputEncoding = [System.Text.UTF8Encoding]::new()
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"
$ErrorActionPreference = "Stop"

# Determine workspace root directory
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
Push-Location -LiteralPath $repoRoot

$serverProcess = $null
$tempCacheDb = $null
$testExitCode = 0
$savedEnv = @{}
foreach ($envName in @(
    "SEARXNG_SECRET",
    "SEARXNG_CACHE_DB",
    "PYTHONDONTWRITEBYTECODE",
    "SEARXNG_SETTINGS_PATH",
    "SEARXNG_RATE_LIMIT",
    "SEARXNG_PORT",
    "SEARXNG_BASE_URL",
    "SEARXNG_API_KEY",
    "SEARXNG_API_KEYS",
    "SEARXNG_BIND_ADDRESS"
)) {
    $envItem = Get-Item -Path ("Env:" + $envName) -ErrorAction SilentlyContinue
    $savedEnv[$envName] = if ($null -ne $envItem) { $envItem.Value } else { $null }
}
Remove-Item -Path "Env:SEARXNG_API_KEY" -ErrorAction SilentlyContinue
Remove-Item -Path "Env:SEARXNG_API_KEYS" -ErrorAction SilentlyContinue
Remove-Item -Path "Env:SEARXNG_BIND_ADDRESS" -ErrorAction SilentlyContinue

function Stop-PortListeners {
    param([int]$Port = 8888)
    try {
        $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        if ($conns) {
            $pids = $conns.OwningProcess | Select-Object -Unique
            foreach ($p in $pids) {
                if ($p -gt 0) {
                    $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $p" -ErrorAction SilentlyContinue
                    $cmdLine = if ($proc -and $proc.CommandLine) { [string]$proc.CommandLine } else { "" }
                    if ($cmdLine -match '(?i)(searx\.webapp|granian)' -or ($cmdLine -and $cmdLine.IndexOf($repoRoot, [System.StringComparison]::OrdinalIgnoreCase) -ge 0)) {
                        Stop-Process -Id $p -Force -ErrorAction SilentlyContinue
                    }
                }
            }
        }
    } catch {
        # Fallback if Get-NetTCPConnection fails
    }
}

try {
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host "SearXNG Test Runner: Initializing Setup" -ForegroundColor Cyan
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host ""

    # Ensure port 8888 is not held by a previous stale SearXNG test run (skip in -Offline mode)
    if (-not $Offline) {
        Stop-PortListeners -Port 8888
    }

    # 1. Install dependencies
    if ($SkipInstall -or $NoMutate) {
        Write-Host "[1/6] Skipping Python dependency installation..." -ForegroundColor Yellow
    } else {
        Write-Host "[1/6] Installing Python dependencies (including -Dev)..." -ForegroundColor Green
        & .\tools\install-requirements.ps1 -Dev
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to install dependencies via install-requirements.ps1"
        }
    }

    # 2. Ensure settings.yml is present.
    Write-Host "[2/6] Checking configuration files..." -ForegroundColor Green
    if (-not (Test-Path -LiteralPath "config\settings.yml")) {
        if ($NoMutate) {
            Write-Host "  -> config\settings.yml not found (-NoMutate active; using defaults/temp)." -ForegroundColor Yellow
        } else {
            Write-Host "  -> config\settings.yml not found; tools\ensure-secret-key.py will seed it from settings.yml.example." -ForegroundColor Yellow
        }
    } else {
        Write-Host "  -> config\settings.yml is present." -ForegroundColor Gray
    }

    # 3. Ensure a secure secret key is configured.
    Write-Host "[3/6] Securing instance secret key..." -ForegroundColor Green
    if ($NoMutate) {
        if (-not $env:SEARXNG_SECRET) {
            $rawKey = $null
            if (Test-Path -LiteralPath "config\secret.key") {
                $rawKey = Get-Content -LiteralPath "config\secret.key" -Raw -ErrorAction SilentlyContinue
            }
            if (-not [string]::IsNullOrWhiteSpace($rawKey)) {
                $env:SEARXNG_SECRET = $rawKey.Trim()
            } else {
                $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
                try {
                    $secretBytes = New-Object byte[] 32
                    $rng.GetBytes($secretBytes)
                    $env:SEARXNG_SECRET = ([System.BitConverter]::ToString($secretBytes) -replace "-", "").ToLowerInvariant()
                } finally {
                    $rng.Dispose()
                }
            }
        }
        $tempCacheDb = Join-Path ([System.IO.Path]::GetTempPath()) ("sxng_run_tests_" + $PID + ".db")
        $env:SEARXNG_CACHE_DB = $tempCacheDb
        $env:PYTHONDONTWRITEBYTECODE = "1"
    } else {
        $secretKeyLines = @(& ".\python\python.exe" "tools\ensure-secret-key.py")
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to verify or generate secure secret key."
        }
        $resolvedSecret = $null
        foreach ($line in $secretKeyLines) {
            if ($null -ne $line -and ([string]$line) -match '^set SEARXNG_SECRET=([0-9a-fA-F]{64})$') {
                $resolvedSecret = $Matches[1]
                break
            }
        }
        if ([string]::IsNullOrEmpty($resolvedSecret)) {
            $safePreview = @(
                $secretKeyLines |
                    Where-Object { $null -ne $_ -and ([string]$_) -notmatch 'SEARXNG_SECRET=' }
            ) -join "; "
            throw "tools\ensure-secret-key.py did not emit a valid 64-char hex SEARXNG_SECRET line. Output lines: $($secretKeyLines.Count) ($safePreview)"
        }
        $env:SEARXNG_SECRET = $resolvedSecret
    }

    # 3.5 Ensure all patches are applied / verified
    Write-Host "  -> Verifying Windows compatibility and feature patches..." -ForegroundColor Green
    if ($NoMutate) {
        & ".\python\python.exe" "-B" "tools\apply-patches.py" "--check"
    } else {
        & ".\python\python.exe" "tools\apply-patches.py"
    }
    # Exit code 2 is the documented non-fatal notice for FEATURE/OPTIONAL patch drift.
    if ($LASTEXITCODE -notin @(0, 2)) {
        throw "Failed to apply/verify patches via apply-patches.py (exit code $LASTEXITCODE)"
    }

    # 4. Run Unit Tests (patch idempotency, engine disabling, secret key generation, agent tools)
    Write-Host "[4/6] Running unit tests..." -ForegroundColor Green
    & ".\python\python.exe" "tools\test_patches.py"
    if ($LASTEXITCODE -ne 0) {
        throw "Unit tests in tools\test_patches.py failed with exit code $LASTEXITCODE"
    }
    & ".\python\python.exe" "tools\test_agent_tools.py"
    if ($LASTEXITCODE -ne 0) {
        throw "Unit tests in tools\test_agent_tools.py failed with exit code $LASTEXITCODE"
    }
    & ".\python\python.exe" "tools\test_agentic_search.py"
    if ($LASTEXITCODE -ne 0) {
        throw "Unit tests in tools\test_agentic_search.py failed with exit code $LASTEXITCODE"
    }
    & ".\python\python.exe" "tools\test_retrieval_pipeline.py"
    if ($LASTEXITCODE -ne 0) {
        throw "Unit tests in tools\test_retrieval_pipeline.py failed with exit code $LASTEXITCODE"
    }
    & ".\python\python.exe" "tools\test_webui.py"
    if ($LASTEXITCODE -ne 0) {
        throw "Unit tests in tools\test_webui.py failed with exit code $LASTEXITCODE"
    }
    & ".\python\python.exe" "tools\test_genai_platform.py"
    if ($LASTEXITCODE -ne 0) {
        throw "Unit tests in tools\test_genai_platform.py failed with exit code $LASTEXITCODE"
    }
    Write-Host "  -> Running challenger adversarial suites..." -ForegroundColor Green
    & ".\python\python.exe" "tests\test_challenger_m2_2_adversarial.py"
    if ($LASTEXITCODE -ne 0) {
        throw "Adversarial tests in tests\test_challenger_m2_2_adversarial.py failed with exit code $LASTEXITCODE"
    }
    & ".\python\python.exe" "tests\test_challenger_m3_1_adversarial.py"
    if ($LASTEXITCODE -ne 0) {
        throw "Adversarial tests in tests\test_challenger_m3_1_adversarial.py failed with exit code $LASTEXITCODE"
    }
    & ".\python\python.exe" "tests\test_challenger_m3_r_adversarial.py"
    if ($LASTEXITCODE -ne 0) {
        throw "Adversarial tests in tests\test_challenger_m3_r_adversarial.py failed with exit code $LASTEXITCODE"
    }
    if ($Offline) {
        Write-Host "  -> Running offline subset of tests\test_challenger_m4_adversarial.py..." -ForegroundColor Yellow
        $m4Cmd = "import sys, unittest; sys.path.insert(0, '.'); from tests import test_challenger_m4_adversarial as m4; loader = unittest.TestLoader(); suite = unittest.TestSuite([loader.loadTestsFromTestCase(obj) for name, obj in vars(m4).items() if isinstance(obj, type) and issubclass(obj, unittest.TestCase) and name != 'TestE2EConcurrencyAndStress']); res = unittest.TextTestRunner(verbosity=1).run(suite); sys.exit(0 if res.wasSuccessful() else 1)"
        & ".\python\python.exe" "-B" "-c" $m4Cmd
    } else {
        & ".\python\python.exe" "tests\test_challenger_m4_adversarial.py"
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Adversarial tests in tests\test_challenger_m4_adversarial.py failed with exit code $LASTEXITCODE"
    }
    Write-Host "  -> Running evaluation benchmark..." -ForegroundColor Green
    & ".\python\python.exe" "tests\evaluation\run_benchmark.py" "--suite" "all" "--mode" "fast" "--min-ndcg" "0.90" "--min-answerability" "0.85"
    if ($LASTEXITCODE -ne 0) {
        throw "Benchmark evaluation (fast) failed with exit code $LASTEXITCODE"
    }
    & ".\python\python.exe" "tests\evaluation\run_benchmark.py" "--suite" "all" "--mode" "balanced" "--min-ndcg" "0.90" "--min-answerability" "0.90" "--eval-mcp-routing" "--min-mcp-accuracy" "1.0"
    if ($LASTEXITCODE -ne 0) {
        throw "Benchmark evaluation (balanced) failed with exit code $LASTEXITCODE"
    }
    & ".\python\python.exe" "tests\evaluation\run_benchmark.py" "--suite" "all" "--mode" "deep" "--min-ndcg" "0.90" "--min-answerability" "0.90"
    if ($LASTEXITCODE -ne 0) {
        throw "Benchmark evaluation (deep) failed with exit code $LASTEXITCODE"
    }
    Write-Host "  -> Running static type check (Pyrefly)..." -ForegroundColor Green
    & ".\python\python.exe" "-m" "pyrefly" "check"
    if ($LASTEXITCODE -ne 0) {
        throw "Pyrefly type checker failed with exit code $LASTEXITCODE"
    }
    $ruffCmd = Get-Command "ruff" -ErrorAction SilentlyContinue
    if (-not $ruffCmd) {
        $fallbackRuff = Join-Path $repoRoot "python\Scripts\ruff.exe"
        if (Test-Path -LiteralPath $fallbackRuff) {
            $ruffCmd = [PSCustomObject]@{ Source = $fallbackRuff }
        }
    }
    if ($ruffCmd) {
        Write-Host "  -> Running linter & code format check (Ruff)..." -ForegroundColor Green
        & $ruffCmd.Source "check" "."
        if ($LASTEXITCODE -ne 0) {
            throw "Ruff linter failed with exit code $LASTEXITCODE"
        }
        & $ruffCmd.Source "format" "--check" "."
        if ($LASTEXITCODE -ne 0) {
            throw "Ruff format check failed with exit code $LASTEXITCODE"
        }
    }
    else {
        if ($RequireLint -or ($env:CI -eq "true")) {
            throw "Ruff executable not found on PATH or at python\Scripts\ruff.exe (required when -RequireLint or CI=true is set)."
        }
        Write-Warning "Ruff executable not found on PATH or at python\Scripts\ruff.exe. Skipping linter checks."
    }
    Write-Host "  [OK] Unit tests, benchmark, and static checks passed!" -ForegroundColor Green

    if ($Offline) {
        Write-Host "[5/6] Skipping live server startup & smoke tests (-Offline active)." -ForegroundColor Yellow
    } else {
    # 5. Start SearXNG server in the background
    Write-Host "[5/6] Starting SearXNG server in background..." -ForegroundColor Green
    if ($NoMutate -and -not (Test-Path -LiteralPath "$repoRoot\config\settings.yml")) {
        $env:SEARXNG_SETTINGS_PATH = "$repoRoot\config\settings.yml.example"
    } else {
        $env:SEARXNG_SETTINGS_PATH = "$repoRoot\config\settings.yml"
    }
    $env:SEARXNG_PORT = "8888"
    Remove-Item -Path "Env:SEARXNG_BASE_URL" -ErrorAction SilentlyContinue
    # The smoke suite deliberately fires dozens of /scrape and /api/scrape_analyze
    # requests in a burst (the SSRF matrix).  The WebUI token-bucket limiter would
    # start answering them with 429 after its 15-request burst, hiding the 400s the
    # suite asserts.  Disable it for this local test server; the limiter itself is
    # covered by tools\test_webui.py and tests\e2e\client.py does the same.
    $env:SEARXNG_RATE_LIMIT = "false"
    
    # Run the server under the embedded python
    $serverProcess = Start-Process -FilePath ".\python\python.exe" `
        -ArgumentList "-m granian --interface wsgi searx.webapp:application --host 127.0.0.1 --port 8888 --blocking-threads 4 --no-ws" `
        -PassThru -NoNewWindow

    # 6. Wait for the server to become responsive
    Write-Host "[6/6] Waiting for server to respond at http://127.0.0.1:8888 ..." -ForegroundColor Green
    $maxRetries = 30
    $serverReady = $false
    for ($i = 1; $i -le $maxRetries; $i++) {
        # Check if the process has exited unexpectedly
        if ($serverProcess.HasExited) {
            throw "SearXNG server process terminated unexpectedly. Exit code: $($serverProcess.ExitCode)"
        }

        try {
            # Attempt to connect to the server
            $response = Invoke-WebRequest -Uri "http://127.0.0.1:8888" -UseBasicParsing -TimeoutSec 1 -ErrorAction Stop
            if ($response.StatusCode -eq 200) {
                $serverReady = $true
                break
            }
        }
        catch {
            # Expected connection failures while server starts up
        }
        Write-Host "  Wait attempt $i/$maxRetries..." -ForegroundColor Gray
        Start-Sleep -Seconds 1
    }

    if (-not $serverReady) {
        throw "SearXNG server did not start successfully or did not respond within $maxRetries seconds."
    }
    Write-Host "SearXNG server is ready and responding!" -ForegroundColor Green
    Write-Host ""

    # Run the smoke tests
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host "Executing Smoke Tests" -ForegroundColor Cyan
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host ""
    
    # Run smoke-test.ps1 and capture the result
    & .\tools\smoke-test.ps1
    $testExitCode = $LASTEXITCODE
    }
}
catch {
    Write-Host ""
    Write-Host "Test Run Error: $_" -ForegroundColor Red
    $testExitCode = 1
}
finally {
    # Always ensure that the background process is terminated cleanly
    if ($serverProcess) {
        Write-Host ""
        Write-Host "Cleaning up: Terminating background SearXNG server..." -ForegroundColor Cyan
        try {
            # Granian may spawn Python worker processes.  Stop-Process only
            # terminates the root process, so an exited root can otherwise
            # leave workers listening on port 8888 after the test run.
            $processIds = @([int]$serverProcess.Id)
            do {
                $previousCount = $processIds.Count
                $processTable = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
                foreach ($candidate in $processTable) {
                    $candidateId = [int]$candidate.ProcessId
                    $parentId = [int]$candidate.ParentProcessId
                    if (($processIds -contains $parentId) -and -not ($processIds -contains $candidateId)) {
                        $processIds += $candidateId
                    }
                }
            } while ($processIds.Count -gt $previousCount)

            for ($index = $processIds.Count - 1; $index -ge 0; $index--) {
                Stop-Process -Id $processIds[$index] -Force -ErrorAction SilentlyContinue
            }
            Write-Host "  [OK] SearXNG server process tree stopped successfully." -ForegroundColor Green
        }
        catch {
            Write-Host "  [WARN] Failed to stop background server: $_" -ForegroundColor Yellow
        }
    }
    # Ensure any lingering SearXNG listeners on 8888 are terminated
    if (-not $Offline) {
        Stop-PortListeners -Port 8888
    }
    if ($NoMutate -and -not [string]::IsNullOrWhiteSpace($tempCacheDb)) {
        foreach ($suffix in @("", "-wal", "-shm", "-journal")) {
            $candidateDb = "$tempCacheDb$suffix"
            if (Test-Path -LiteralPath $candidateDb) {
                Remove-Item -LiteralPath $candidateDb -Force -ErrorAction SilentlyContinue
            }
        }
    }
    foreach ($envName in $savedEnv.Keys) {
        $prevVal = $savedEnv[$envName]
        if ($null -eq $prevVal) {
            Remove-Item -Path ("Env:" + $envName) -ErrorAction SilentlyContinue
        } else {
            Set-Item -Path ("Env:" + $envName) -Value $prevVal
        }
    }
    Pop-Location
    
    # Exit with the test exit code
    exit $testExitCode
}
