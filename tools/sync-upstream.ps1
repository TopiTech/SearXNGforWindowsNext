param(
    [string]$UpstreamUrl = "https://github.com/searxng/searxng.git",
    [string]$Ref = "master",
    [string]$TempDir = ".upstream-tmp",
    [switch]$CleanTemp,
    [switch]$AllowInsecureUrl,
    [switch]$Dev
)

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
} catch [System.IO.IOException] {
    # Ignore when stdout/console handle is redirected or unavailable.
}
$OutputEncoding = [System.Text.UTF8Encoding]::new()
$ErrorActionPreference = "Stop"

function Assert-Command {
    param([string]$Name)
    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) {
        throw "Required command not found: $Name. Please install or add to PATH."
    }
}

function Initialize-Directory {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) {
        New-Item -ItemType Directory -Path $Path | Out-Null
    }
}

function Remove-UrlCredentials {
    param([string]$Url)
    if ($Url -match '^([a-z][a-z0-9+.-]*://)[^/@\s]+@(.+)$') {
        return ($Matches[1] + $Matches[2])
    }
    return $Url
}

function Assert-UpstreamUrl {
    param([string]$Url, [switch]$AllowInsecure)
    if ([string]::IsNullOrWhiteSpace($Url)) {
        throw "UpstreamUrl must not be empty."
    }
    if ($Url -match '[\r\n\x00-\x1f\x7f]' -or $Url.TrimStart().StartsWith("-")) {
        throw "Invalid UpstreamUrl: $(Remove-UrlCredentials $Url)"
    }
    $pattern = if ($AllowInsecure) { '^(https?|git)://[^\s]+$' } else { '^https://[^\s]+$' }
    if ($Url -notmatch $pattern) {
        $expected = if ($AllowInsecure) { 'http://, https://, or git://' } else { 'https:// (pass -AllowInsecureUrl to permit http:// or git://)' }
        throw "Unsupported UpstreamUrl scheme (expected $expected): $(Remove-UrlCredentials $Url)"
    }
}

function Assert-UpstreamRef {
    param([string]$Value)

    if ([string]::IsNullOrWhiteSpace($Value)) {
        throw "Upstream ref must not be empty."
    }
    if ($Value.StartsWith("-")) {
        throw "Invalid upstream ref (must not start with '-'): $Value"
    }
    if ($Value -match '[\x00-\x1F\x7F]') {
        throw "Upstream ref contains control characters."
    }
    if ($Value -ceq "HEAD") {
        return
    }

    $prevEap = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        & git check-ref-format --branch $Value 2>$null | Out-Null
    }
    finally {
        $ErrorActionPreference = $prevEap
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Invalid upstream ref: $Value"
    }
}

function Resolve-WorkspaceChildPath {
    param(
        [string]$Root,
        [string]$RelativePath,
        [string]$Label
    )

    if ([string]::IsNullOrWhiteSpace($RelativePath)) {
        throw "$Label must not be empty."
    }
    if ([System.IO.Path]::IsPathRooted($RelativePath)) {
        throw "$Label must be a path relative to the workspace: $RelativePath"
    }

    $rootFull = [System.IO.Path]::GetFullPath($Root).TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar)
    $candidate = [System.IO.Path]::GetFullPath((Join-Path $rootFull $RelativePath))
    $rootPrefix = $rootFull + [System.IO.Path]::DirectorySeparatorChar
    if (-not $candidate.StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "$Label must stay inside the workspace: $RelativePath"
    }
    return $candidate
}

function Write-Section {
    param([string]$Message)
    Write-Host ""
    Write-Host $Message -ForegroundColor Cyan
}

function Sync-MirrorItem {
    param([string]$Src, [string]$Dst, [int]$MaxRetries = 5)
    $parent = Split-Path -Parent $Dst
    Initialize-Directory $parent
    $leaf = Split-Path -Leaf $Dst
    $staging = Join-Path $parent (".$leaf.staging.$PID")
    $backup = Join-Path $parent (".$leaf.prev.$PID")

    if (Test-Path -LiteralPath $staging) {
        Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction Stop
    }
    if (Test-Path -LiteralPath $backup) {
        Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction Stop
    }

    # Copy into staging first so a mid-copy failure never destroys $Dst.
    for ($retry = 1; $retry -le $MaxRetries; $retry++) {
        try {
            if (Test-Path -LiteralPath $staging) {
                Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction SilentlyContinue
            }
            Copy-Item -LiteralPath $Src -Destination $staging -Recurse -Force -ErrorAction Stop
            break
        }
        catch {
            if ($retry -eq $MaxRetries) {
                if (Test-Path -LiteralPath $staging) {
                    Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction SilentlyContinue
                }
                throw "Failed to stage copy from $Src to $staging after $MaxRetries attempts: $_"
            }
            Write-Host "  [WARN] File locked while staging copy to $staging. Retrying ($retry/$MaxRetries)..." -ForegroundColor Yellow
            Start-Sleep -Milliseconds (500 * $retry)
        }
    }

    $movedOriginal = $false
    try {
        if (Test-Path -LiteralPath $Dst) {
            for ($retry = 1; $retry -le $MaxRetries; $retry++) {
                try {
                    Move-Item -LiteralPath $Dst -Destination $backup -Force -ErrorAction Stop
                    $movedOriginal = $true
                    break
                }
                catch {
                    if ($retry -eq $MaxRetries) {
                        throw "Failed to move existing $Dst to backup after $MaxRetries attempts: $_"
                    }
                    Write-Host "  [WARN] File locked while backing up $Dst. Retrying ($retry/$MaxRetries)..." -ForegroundColor Yellow
                    Start-Sleep -Milliseconds (500 * $retry)
                }
            }
        }
        Move-Item -LiteralPath $staging -Destination $Dst -Force -ErrorAction Stop
    }
    catch {
        if ($movedOriginal -and (Test-Path -LiteralPath $backup) -and -not (Test-Path -LiteralPath $Dst)) {
            Move-Item -LiteralPath $backup -Destination $Dst -Force -ErrorAction SilentlyContinue
        }
        if (Test-Path -LiteralPath $staging) {
            Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction SilentlyContinue
        }
        throw "Failed to swap staged directory into $Dst (original restored if moved): $_"
    }

    if ($movedOriginal -and (Test-Path -LiteralPath $backup)) {
        try {
            Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction Stop
        }
        catch {
            Write-Host "  [WARN] Sync succeeded, but could not remove old backup $backup : $_" -ForegroundColor Yellow
        }
    }
}

function Invoke-GitAction {
    param([string[]]$GitArgs, [string]$WorkingDirectory)
    $displayArgs = $GitArgs | ForEach-Object { Remove-UrlCredentials $_ }
    Write-Host ("→ git " + ($displayArgs -join " ")) -ForegroundColor Cyan
    Push-Location -LiteralPath $WorkingDirectory
    $prevEap = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        & git @GitArgs
        if ($LASTEXITCODE -ne 0) {
            throw "git failed with exit code $LASTEXITCODE"
        }
    }
    finally {
        $ErrorActionPreference = $prevEap
        Pop-Location
    }
}

# === PRE-FLIGHT CHECKS ===
Write-Host "Performing pre-flight checks..." -ForegroundColor Cyan
@("git") | ForEach-Object { Assert-Command $_ }
Assert-UpstreamRef -Value $Ref
Assert-UpstreamUrl -Url $UpstreamUrl -AllowInsecure:$AllowInsecureUrl
Write-Host "[OK] All required commands found" -ForegroundColor Green
Write-Host ""

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$tempRoot = Resolve-WorkspaceChildPath -Root $repoRoot -RelativePath $TempDir -Label "TempDir"
$safeUpstreamUrl = Remove-UrlCredentials $UpstreamUrl
$syncBackupDir = Join-Path $tempRoot ".sync-backup"
$backupEntries = [System.Collections.Generic.List[hashtable]]::new()
$syncMutated = $false
$syncCommitted = $false
$rollbackFailed = $false

function Backup-SyncTarget {
    param([string]$TargetPath, [string]$BackupName)
    $existed = Test-Path -LiteralPath $TargetPath
    $isDir = $false
    $backupPath = Join-Path $syncBackupDir $BackupName
    if ($existed) {
        $item = Get-Item -LiteralPath $TargetPath -Force
        $isDir = $item.PSIsContainer
        Initialize-Directory (Split-Path -Parent $backupPath)
        Copy-Item -LiteralPath $TargetPath -Destination $backupPath -Recurse -Force -ErrorAction Stop
    }
    $backupEntries.Add(@{
        TargetPath = $TargetPath
        BackupPath = $backupPath
        Existed    = $existed
        IsDir      = $isDir
    }) | Out-Null
}

function Restore-SyncBackups {
    $hadError = $false
    for ($i = $backupEntries.Count - 1; $i -ge 0; $i--) {
        $entry = $backupEntries[$i]
        $target = [string]$entry.TargetPath
        $backup = [string]$entry.BackupPath
        $existed = [bool]$entry.Existed
        try {
            if ($existed -and (Test-Path -LiteralPath $backup)) {
                if ($entry.IsDir) {
                    Sync-MirrorItem -Src $backup -Dst $target
                } else {
                    Initialize-Directory (Split-Path -Parent $target)
                    Copy-Item -LiteralPath $backup -Destination $target -Force -ErrorAction Stop
                }
            } elseif (-not $existed -and (Test-Path -LiteralPath $target)) {
                Remove-Item -LiteralPath $target -Recurse -Force -ErrorAction Stop
            }
        }
        catch {
            $hadError = $true
            Write-Host "  [ERROR] Failed to restore $target from backup: $_" -ForegroundColor Red
        }
    }
    return (-not $hadError)
}

Push-Location -LiteralPath $repoRoot

try {
    Write-Host "Workspace configuration:" -ForegroundColor Cyan
    Write-Host "  Repo root:     $repoRoot"
    Write-Host "  Temp staging:  $tempRoot"
    Write-Host "  Upstream ref:  $Ref"
    Write-Host "  Upstream URL:  $safeUpstreamUrl"
    Write-Host ""

    # Clean temp directory
    if (Test-Path -LiteralPath $tempRoot) {
        Remove-Item -LiteralPath $tempRoot -Recurse -Force
    }
    Initialize-Directory $tempRoot

    Write-Host "Cloning sparse checkout from upstream..." -ForegroundColor Green
    Invoke-GitAction -GitArgs @("init") -WorkingDirectory $tempRoot
    Invoke-GitAction -GitArgs @("remote", "add", "upstream", "--", $UpstreamUrl) -WorkingDirectory $tempRoot
    Invoke-GitAction -GitArgs @("sparse-checkout", "init", "--no-cone") -WorkingDirectory $tempRoot

    # Define sparse checkout patterns (safe, minimal sync)
    $sparsePatterns = @(
        "/searx/",
        "/searxng_extra/",
        "/requirements.txt",
        "/requirements-server.txt",
        "/setup.py",
        "/README.rst",
        "/LICENSE"
    )

    $scFile = Join-Path $tempRoot ".git\info\sparse-checkout"
    [System.IO.File]::WriteAllLines($scFile, $sparsePatterns, (New-Object System.Text.UTF8Encoding($false)))

    $isShortSha = $Ref -match '^[0-9a-fA-F]{7,39}$'
    if ($isShortSha) {
        Write-Host "[WARN] '$Ref' looks like an abbreviated commit SHA. Shallow fetch (--depth 1) often fails for short SHAs on GitHub; prefer a full 40-character commit SHA or branch/tag ref." -ForegroundColor Yellow
    }

    try {
        Invoke-GitAction -GitArgs @("fetch", "--depth", "1", "upstream", $Ref) -WorkingDirectory $tempRoot
    }
    catch {
        if ($isShortSha) {
            throw "Shallow fetch (--depth 1) failed for abbreviated SHA '$Ref'. GitHub typically rejects short SHAs on shallow fetches; pass the full 40-character commit SHA or a branch/tag ref. Original error: $_"
        }
        throw
    }
    # Upstream added utils/templates/*:socket files (colon in name). They are
    # outside the sparse allowlist above, but git's NTFS path validation
    # (core.protectNTFS, default on Windows) rejects the whole tree at
    # checkout even for excluded paths. Disable it only for this checkout
    # in the throwaway staging repo; sparse-checkout still limits writes
    # to the allowlisted paths, none of which contain NTFS-invalid names.
    Invoke-GitAction -GitArgs @("-c", "core.protectNTFS=false", "checkout", "FETCH_HEAD") -WorkingDirectory $tempRoot

    $commitSha = (git -C $tempRoot rev-parse HEAD)
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($commitSha)) {
        throw "Failed to resolve upstream HEAD commit SHA."
    }
    $commitSha = $commitSha.Trim()
    $commitDate = (git -C $tempRoot show -s --format=%cI HEAD)
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($commitDate)) {
        throw "Failed to resolve upstream HEAD commit date."
    }
    $commitDate = $commitDate.Trim()

    Write-Host "[OK] Upstream checkout successful" -ForegroundColor Green
    Write-Host "  Commit:  $commitSha"
    Write-Host "  Date:    $commitDate"
    Write-Host ""

    # Sync core packages
    $sitePackages = Join-Path $repoRoot "python\Lib\site-packages"
    Write-Host "Syncing packages..." -ForegroundColor Green

    $srcSearx = Join-Path $tempRoot "searx"
    if (-not (Test-Path -LiteralPath $srcSearx)) {
        throw "ERROR: Upstream searx/ directory not found. Upstream structure may have changed."
    }
    $srcReqPath = Join-Path $tempRoot "requirements.txt"
    if (-not (Test-Path -LiteralPath $srcReqPath)) {
        throw "ERROR: Upstream requirements.txt not found at $srcReqPath. Upstream structure may have changed."
    }

    # Snapshot all files/directories we are about to mutate so failures leave a consistent state.
    if (Test-Path -LiteralPath $syncBackupDir) {
        Remove-Item -LiteralPath $syncBackupDir -Recurse -Force -ErrorAction Stop
    }
    Initialize-Directory $syncBackupDir
    $dstSearx = Join-Path $sitePackages "searx"
    $srcExtra = Join-Path $tempRoot "searxng_extra"
    $dstExtra = Join-Path $sitePackages "searxng_extra"
    $oldReqPath = Join-Path $repoRoot "config\requirements.upstream.txt"
    $oldSrvReqPath = Join-Path $repoRoot "config\requirements-server.upstream.txt"
    $setupUpstreamPath = Join-Path $repoRoot "config\setup.upstream.py"
    $readmeUpstreamPath = Join-Path $repoRoot "config\README.upstream.rst"
    $versionPath = Join-Path $repoRoot "UPSTREAM_VERSION.txt"
    $settingsExampleCfg = Join-Path $repoRoot "config\settings.yml.example"
    $settingsLocalCfg = Join-Path $repoRoot "config\settings.yml"

    Backup-SyncTarget -TargetPath $dstSearx -BackupName "searx"
    if (Test-Path -LiteralPath $srcExtra) {
        Backup-SyncTarget -TargetPath $dstExtra -BackupName "searxng_extra"
    }
    Backup-SyncTarget -TargetPath $settingsExampleCfg -BackupName "config/settings.yml.example"
    Backup-SyncTarget -TargetPath $settingsLocalCfg -BackupName "config/settings.yml"
    Backup-SyncTarget -TargetPath $oldReqPath -BackupName "config/requirements.upstream.txt"
    Backup-SyncTarget -TargetPath $oldSrvReqPath -BackupName "config/requirements-server.upstream.txt"
    Backup-SyncTarget -TargetPath $setupUpstreamPath -BackupName "config/setup.upstream.py"
    Backup-SyncTarget -TargetPath $readmeUpstreamPath -BackupName "config/README.upstream.rst"
    Backup-SyncTarget -TargetPath $versionPath -BackupName "UPSTREAM_VERSION.txt"
    Backup-SyncTarget -TargetPath (Join-Path $repoRoot "python\.patches_backup") -BackupName "python/.patches_backup"
    Backup-SyncTarget -TargetPath (Join-Path $repoRoot "python\.patches_cache.json") -BackupName "python/.patches_cache.json"

    $syncMutated = $true
    Sync-MirrorItem -Src $srcSearx -Dst $dstSearx
    Write-Host "  -> searx/"

    # Validate engines referenced in configuration files: if an upstream sync removed
    # an engine module, mark the corresponding engine entry as disabled to avoid
    # runtime module-not-found errors.
    # Check both the tracked template (config\settings.yml.example) and the local
    # config (config\settings.yml, if present).
    Write-Host "Validating engine modules referenced in configuration files..." -ForegroundColor Green
    $enginesDir = Join-Path $sitePackages "searx\engines"
    $pythonExe = Join-Path $repoRoot "python\python.exe"
    if (-not (Test-Path -LiteralPath $pythonExe)) {
        $cmd = Get-Command "python" -ErrorAction SilentlyContinue
        if ($cmd) {
            $pythonExe = $cmd.Source
        }
    }
    $disableScript = Join-Path $repoRoot "tools\disable-missing-engines.py"
    $targetSettingsFiles = @(
        $settingsExampleCfg,
        $settingsLocalCfg,
        (Join-Path $sitePackages "searx\settings.yml")
    )
    foreach ($cfgPath in $targetSettingsFiles) {
        if (Test-Path -LiteralPath $cfgPath) {
            try {
                if (Test-Path -LiteralPath $pythonExe) {
                    & $pythonExe $disableScript $cfgPath $enginesDir
                    if ($LASTEXITCODE -ne 0) {
                        throw "Engine validation failed for $cfgPath with exit code $LASTEXITCODE"
                    }
                } else {
                    throw "Python executable not found at: $pythonExe"
                }
            }
            catch {
                throw "Could not validate $cfgPath : $_"
            }
        }
    }

    if (Test-Path -LiteralPath $srcExtra) {
        Sync-MirrorItem -Src $srcExtra -Dst $dstExtra
        Write-Host "  -> searxng_extra/"
    }

    # Track requirements changes for user notification
    $oldReqHash = if (Test-Path -LiteralPath $oldReqPath) { (Get-FileHash -LiteralPath $oldReqPath).Hash } else { "" }
    $oldSrvReqHash = if (Test-Path -LiteralPath $oldSrvReqPath) { (Get-FileHash -LiteralPath $oldSrvReqPath).Hash } else { "" }

    # Copy requirements and other metadata
    Write-Host "Syncing configuration files..." -ForegroundColor Green
    Copy-Item -LiteralPath $srcReqPath $oldReqPath -Force
    Write-Host "  -> requirements.txt"

    if (Test-Path -LiteralPath (Join-Path $tempRoot "requirements-server.txt")) {
        Copy-Item -LiteralPath (Join-Path $tempRoot "requirements-server.txt") $oldSrvReqPath -Force
    } elseif (Test-Path -LiteralPath $oldSrvReqPath) {
        Remove-Item -LiteralPath $oldSrvReqPath -Force
    }
    if (Test-Path -LiteralPath (Join-Path $tempRoot "setup.py")) {
        Copy-Item -LiteralPath (Join-Path $tempRoot "setup.py") $setupUpstreamPath -Force
    }
    if (Test-Path -LiteralPath (Join-Path $tempRoot "README.rst")) {
        Copy-Item -LiteralPath (Join-Path $tempRoot "README.rst") $readmeUpstreamPath -Force
    }

    # Install updated dependencies when requirements or server requirements changed
    $newReqHash = (Get-FileHash -LiteralPath $oldReqPath).Hash
    $newSrvReqHash = if (Test-Path -LiteralPath $oldSrvReqPath) { (Get-FileHash -LiteralPath $oldSrvReqPath).Hash } else { "" }
    $requirementsChanged = ($oldReqHash -ne $newReqHash) -or ($oldSrvReqHash -ne $newSrvReqHash)
    if ($requirementsChanged) {
        Write-Host ""
        Write-Host "[WARN] NOTICE: Upstream requirements.txt has changed; updating dependencies..." -ForegroundColor Yellow
        $installArgs = @{}
        if ($Dev) { $installArgs["Dev"] = $true }
        & (Join-Path $repoRoot "tools\install-requirements.ps1") @installArgs
        if ($LASTEXITCODE -ne 0) {
            throw "install-requirements.ps1 exited with code $LASTEXITCODE after upstream requirements change"
        }
    }

    Write-Host "Updating UPSTREAM_VERSION.txt..." -ForegroundColor Green
    $versionText = @"
upstream_url=$safeUpstreamUrl
ref_requested=$Ref
resolved_commit=$commitSha
resolved_commit_date=$commitDate
synced_at=$(Get-Date -Format o)

"@
    [System.IO.File]::WriteAllText(
        $versionPath,
        ($versionText -replace "`r`n", "`n"),
        [System.Text.UTF8Encoding]::new($false)
    )

    Write-Host ""
    Write-Host "Applying Windows-specific patches..." -ForegroundColor Green
    try {
        & (Join-Path $repoRoot "tools\apply-windows-patches.ps1") -Strict --force --rollback-on-failure
    }
    catch {
        Write-Host ""
        Write-Host "[ERROR] Upstream synchronization failed: Windows patches did not apply cleanly!" -ForegroundColor Red
        Write-Host "  Upstream commit $commitSha may contain breaking structural changes." -ForegroundColor Red
        Write-Host "  To view the failure diagnostics report, run:" -ForegroundColor Yellow
        Write-Host "    .\python\python.exe tools\apply-patches.py --check" -ForegroundColor Yellow
        Write-Host "  To restore files to their pre-patch state, run:" -ForegroundColor Yellow
        Write-Host "    .\python\python.exe tools\apply-patches.py --rollback" -ForegroundColor Yellow
        throw
    }

    Write-Host ""
    Write-Host "Verifying AI-First UI and critical patch integrity..." -ForegroundColor Green
    try {
        $prevEap = $ErrorActionPreference
        try {
            $ErrorActionPreference = "Continue"
            $depsReady = & $pythonExe -c "import idna, flask; print('OK')" 2>$null
            $depsExit = $LASTEXITCODE
        }
        finally {
            $ErrorActionPreference = $prevEap
        }
        if ($depsExit -ne 0 -or $depsReady -ne "OK") {
            Write-Host "  Installing dependencies required for integrity verification..." -ForegroundColor Yellow
            $installArgs = @{}
            if ($Dev) { $installArgs["Dev"] = $true }
            & (Join-Path $repoRoot "tools\install-requirements.ps1") @installArgs
            if ($LASTEXITCODE -ne 0) {
                throw "install-requirements.ps1 exited with code $LASTEXITCODE"
            }
        }
        & $pythonExe (Join-Path $repoRoot "tools\test_patches.py")
        if ($LASTEXITCODE -ne 0) {
            throw "Patch integrity tests exited with code $LASTEXITCODE"
        }
        Write-Host "  [OK] AI-First UI and patch integrity verified." -ForegroundColor Green
    }
    catch {
        Write-Host ""
        Write-Host "[ERROR] Upstream synchronization applied patches, but post-sync integrity verification failed!" -ForegroundColor Red
        Write-Host "  AI-First UI integration or critical routes may have been broken by upstream changes." -ForegroundColor Red
        Write-Host "  Run: .\python\python.exe tools\test_patches.py for full failure diagnostics." -ForegroundColor Yellow
        throw
    }

    $syncCommitted = $true
    Write-Host ""
    Write-Host "[OK] Upstream synchronization complete!" -ForegroundColor Green
}
catch {
    if ($syncMutated -and -not $syncCommitted) {
        Write-Host ""
        Write-Host "[WARN] Rolling back synced files to pre-sync state..." -ForegroundColor Yellow
        if (Restore-SyncBackups) {
            Write-Host "  [OK] Pre-sync state restored." -ForegroundColor Green
        } else {
            $rollbackFailed = $true
            Write-Host "  [ERROR] Partial rollback failure; backup retained at: $syncBackupDir" -ForegroundColor Red
        }
    }
    throw
}
finally {
    Pop-Location
    if (-not $rollbackFailed -and (Test-Path -LiteralPath $syncBackupDir)) {
        try {
            Remove-Item -LiteralPath $syncBackupDir -Recurse -Force
        }
        catch {
            Write-Host "[WARN] Could not remove sync backup directory: $_" -ForegroundColor Yellow
        }
    }
    if ($CleanTemp -and -not $rollbackFailed -and (Test-Path -LiteralPath $tempRoot)) {
        Write-Host "Cleaning temporary directory..." -ForegroundColor Gray
        try {
            Remove-Item -LiteralPath $tempRoot -Recurse -Force
        }
        catch {
            Write-Host "[WARN] Could not remove temp directory: $_" -ForegroundColor Yellow
        }
    }
}
