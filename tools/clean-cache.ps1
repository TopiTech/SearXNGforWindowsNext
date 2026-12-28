# SearXNG for Windows — Multi-Tier Cache & Storage Optimizer
# Safely removes temporary files, caches, unused translation sources, and development assets.
#
# Usage:
#   .\tools\clean-cache.ps1                  # Level 1: Safe cleanup (__pycache__, untracked .po, .map, .tmp)
#   .\tools\clean-cache.ps1 -Deep            # Level 2: Deep cleanup (+ Babel locale pruning, pip cache)
#   .\tools\clean-cache.ps1 -GitGc           # Level 3: Compact .git objects database
#   .\tools\clean-cache.ps1 -UninstallDev    # Level 4: Remove development packages (pyrefly, ruff)

param(
    [switch]$Deep,
    [switch]$PruneBabel,
    [switch]$GitGc,
    [switch]$UninstallDev,
    [switch]$ForceUntrackedCheck
)

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
} catch [System.IO.IOException] {
}
$OutputEncoding = [System.Text.UTF8Encoding]::new()
$ErrorActionPreference = "Continue"

$workspaceRoot = Split-Path -Parent $PSScriptRoot
$pythonExe = Join-Path $workspaceRoot "python\python.exe"

# Never delete files tracked by git.  The whitelisted upstream tree under
# python/Lib/site-packages/searx/ is version-controlled, including its .po
# translation sources and static *.map files.  Treating "unused at runtime"
# as "safe to delete" left dozens of deleted tracked files in the working
# tree.  The tracked set is resolved once so every Remove-FileSafe call can
# skip it.
$trackedFiles = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
$trackedListAvailable = $false
if (Get-Command "git" -ErrorAction SilentlyContinue) {
    $trackedRaw = @(& git -c core.quotePath=false -C $workspaceRoot ls-files 2>$null)
    if ($LASTEXITCODE -eq 0) {
        $trackedListAvailable = $true
        foreach ($relPath in $trackedRaw) {
            if ($relPath) {
                $trackedFiles.Add([System.IO.Path]::GetFullPath((Join-Path $workspaceRoot $relPath))) | Out-Null
            }
        }
    } else {
        Write-Host "[WARN] git ls-files failed (exit $LASTEXITCODE); Stage 1.3 (.tmp_*), Stage 2 (.po/.map), Stage 3 (Babel/backup), and Stage 4 (dev tool) deletions will be skipped unless -ForceUntrackedCheck is specified." -ForegroundColor Yellow
    }
} else {
    Write-Host "[WARN] git command not found; Stage 1.3 (.tmp_*), Stage 2 (.po/.map), Stage 3 (Babel/backup), and Stage 4 (dev tool) deletions will be skipped unless -ForceUntrackedCheck is specified." -ForegroundColor Yellow
}
$skippedTrackedCount = 0
$failedDeleteCount = 0

Write-Host "SearXNG for Windows — Cache & Storage Optimizer" -ForegroundColor Cyan
Write-Host "================================================" -ForegroundColor Cyan
Write-Host "Target directory : $workspaceRoot" -ForegroundColor Gray
Write-Host "Mode             : $(if ($Deep) { 'Deep Clean (-Deep)' } else { 'Standard Safe Clean' })" -ForegroundColor Gray
if ($GitGc) { Write-Host "Git Optimization : Enabled (-GitGc)" -ForegroundColor Gray }
if ($UninstallDev) { Write-Host "Dev Tools Clean  : Enabled (-UninstallDev)" -ForegroundColor Gray }
Write-Host ""

$cleanedFilesCount = 0
$cleanedDirsCount = 0
$freedBytes = 0

function Remove-FileSafe {
    param([string]$FilePath)
    if (Test-Path -LiteralPath $FilePath) {
        try {
            $item = Get-Item -LiteralPath $FilePath -Force -ErrorAction Stop
            if ($item -and -not $item.PSIsContainer) {
                $fullPath = [System.IO.Path]::GetFullPath($FilePath)
                if ($script:trackedFiles.Contains($fullPath)) {
                    # Version-controlled file: never delete it from the working tree.
                    $script:skippedTrackedCount++
                    return $false
                }
                $len = $item.Length
                Remove-Item -LiteralPath $FilePath -Force -ErrorAction Stop
                $script:freedBytes += $len
                $script:cleanedFilesCount++
                return $true
            }
        } catch {
            $script:failedDeleteCount++
        }
    }
    return $false
}

function Remove-DirectorySafe {
    param([string]$DirPath)
    if (Test-Path -LiteralPath $DirPath) {
        try {
            $dirInfo = Get-Item -LiteralPath $DirPath -Force -ErrorAction Stop
            if ($dirInfo.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
                Write-Warning "Skipping reparse point directory: $DirPath"
                return $false
            }
            $reparseChild = Get-ChildItem -LiteralPath $DirPath -Recurse -Directory -Force -ErrorAction SilentlyContinue |
                Where-Object { $_.Attributes -band [System.IO.FileAttributes]::ReparsePoint } |
                Select-Object -First 1
            if ($null -ne $reparseChild) {
                Write-Warning "Skipping directory containing reparse point ($($reparseChild.FullName)): $DirPath"
                return $false
            }
            $items = @(Get-ChildItem -LiteralPath $DirPath -Recurse -File -Force -ErrorAction SilentlyContinue)
            foreach ($it in $items) {
                $fullPath = [System.IO.Path]::GetFullPath($it.FullName)
                if ($script:trackedFiles.Contains($fullPath)) {
                    $script:skippedTrackedCount++
                    return $false
                }
            }
            $dirBytes = 0L
            foreach ($it in $items) {
                $dirBytes += $it.Length
            }
            Remove-Item -LiteralPath $DirPath -Recurse -Force -ErrorAction Stop
            $script:freedBytes += $dirBytes
            $script:cleanedFilesCount += $items.Count
            $script:cleanedDirsCount++
            return $true
        } catch {
            $script:failedDeleteCount++
        }
    }
    return $false
}

# --- Stage 1: Bytecode & Temporary Caches ---
Write-Host "[1/5] Cleaning Python bytecode and temporary caches..." -ForegroundColor Yellow

# 1.1 Remove __pycache__ directories
$pycacheDirs = Get-ChildItem -LiteralPath $workspaceRoot -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Where-Object { $_.FullName -notmatch '\\\.git\\' }
foreach ($dir in $pycacheDirs) {
    Remove-DirectorySafe -DirPath $dir.FullName | Out-Null
}

# 1.2 Remove stray .pyc and .pyo files
$pycFiles = Get-ChildItem -LiteralPath $workspaceRoot -Recurse -File -ErrorAction SilentlyContinue |
    Where-Object { ($_.Extension -eq '.pyc' -or $_.Extension -eq '.pyo') -and $_.FullName -notmatch '\\\.git\\' }
foreach ($f in $pycFiles) {
    Remove-FileSafe -FilePath $f.FullName | Out-Null
}

# 1.3 Remove stale repo-owned temporary files older than 10 minutes in known directories
if (-not $trackedListAvailable -and -not $ForceUntrackedCheck) {
    Write-Host "      Skipping .tmp_* cleanup (git tracked-file list unavailable; pass -ForceUntrackedCheck to override)." -ForegroundColor Yellow
} else {
    $tmpCutoff = (Get-Date).AddMinutes(-10)
    $tmpPattern = '^\.tmp_(key|settings|patch|cfg|settings_sync|bundle)_'
    $tmpSearchRoots = @(
        (Join-Path $workspaceRoot "config"),
        (Join-Path $workspaceRoot "data"),
        (Join-Path $workspaceRoot "python"),
        (Join-Path $workspaceRoot "tools")
    )
    foreach ($tmpRoot in $tmpSearchRoots) {
        if (Test-Path -LiteralPath $tmpRoot) {
            $tmpFiles = Get-ChildItem -LiteralPath $tmpRoot -Recurse -File -Filter ".tmp_*" -ErrorAction SilentlyContinue |
                Where-Object { $_.Name -match $tmpPattern -and $_.FullName -notmatch '\\\.git\\' -and $_.LastWriteTime -lt $tmpCutoff }
            foreach ($tmp in $tmpFiles) {
                Remove-FileSafe -FilePath $tmp.FullName | Out-Null
            }
        }
    }
}

# 1.4 Remove Ruff cache
$ruffCache = Join-Path $workspaceRoot ".ruff_cache"
if (Test-Path -LiteralPath $ruffCache) { Remove-DirectorySafe -DirPath $ruffCache | Out-Null }


# --- Stage 2: Unused Runtime Assets (PO sources & Source Maps) ---
if (-not $trackedListAvailable -and -not $ForceUntrackedCheck) {
    Write-Host "[2/5] Skipping .po/.map cleanup (git tracked-file list unavailable; pass -ForceUntrackedCheck to override)." -ForegroundColor Yellow
} else {
Write-Host "[2/5] Cleaning unused translation sources (.po) & source maps (.map)..." -ForegroundColor Yellow

# 2.1 SearXNG translations: Remove .po files (Python gettext only reads compiled .mo at runtime).
#     Git-tracked .po sources are preserved by Remove-FileSafe.
$translationsDir = Join-Path $workspaceRoot "python\Lib\site-packages\searx\translations"
if (Test-Path -LiteralPath $translationsDir) {
    $poFiles = Get-ChildItem -LiteralPath $translationsDir -Recurse -File -Filter "*.po" -ErrorAction SilentlyContinue
    foreach ($po in $poFiles) {
        Remove-FileSafe -FilePath $po.FullName | Out-Null
    }
}

# 2.2 Themes static: Remove JS/CSS source maps (*.js.map, *.css.map)
$staticDir = Join-Path $workspaceRoot "python\Lib\site-packages\searx\static"
if (Test-Path -LiteralPath $staticDir) {
    $mapFiles = Get-ChildItem -LiteralPath $staticDir -Recurse -File -Filter "*.map" -ErrorAction SilentlyContinue
    foreach ($m in $mapFiles) {
        Remove-FileSafe -FilePath $m.FullName | Out-Null
    }
}
}


# --- Stage 3: Deep Package Pruning (Optional / -Deep) ---
if ($Deep -or $PruneBabel) {
    Write-Host "[3/5] Performing deep pruning (Babel locale-data & pip cache)..." -ForegroundColor Yellow

    # 3.1 Prune unneeded Babel locale-data files (keep root + major languages: en, ja, zh, de, fr, es, it, ko, ru, pt)
    if (-not $trackedListAvailable -and -not $ForceUntrackedCheck) {
        Write-Host "      Skipping Babel locale pruning (git tracked-file list unavailable; pass -ForceUntrackedCheck to override)." -ForegroundColor Yellow
    } else {
        $babelLocaleDir = Join-Path $workspaceRoot "python\Lib\site-packages\babel\locale-data"
        if (Test-Path -LiteralPath $babelLocaleDir) {
            $allowedPrefixes = @('root', 'en', 'ja', 'zh', 'de', 'fr', 'es', 'it', 'ko', 'ru', 'pt')
            $localeFiles = Get-ChildItem -LiteralPath $babelLocaleDir -File -Filter "*.dat" -ErrorAction SilentlyContinue
            $babelPrunedCount = 0
            foreach ($lf in $localeFiles) {
                $baseName = $lf.BaseName.Split('_')[0].ToLower()
                if ($allowedPrefixes -notcontains $baseName) {
                    if (Remove-FileSafe -FilePath $lf.FullName) {
                        $babelPrunedCount++
                    }
                }
            }
            if ($babelPrunedCount -gt 0) {
                Write-Host "      Pruned $babelPrunedCount unused Babel locale definitions." -ForegroundColor Gray
            }
        }
    }

    # 3.2 Purge pip download wheel cache
    if (Test-Path -LiteralPath $pythonExe) {
        Write-Host "      Purging pip local wheel cache..." -ForegroundColor Gray
        & $pythonExe -m pip cache purge --quiet 2>$null
        if ($LASTEXITCODE -ne 0) {
            Write-Host "      [WARN] pip cache purge exited with code $LASTEXITCODE." -ForegroundColor Yellow
        }
    }

    # 3.3 Purge patch rollback backups (only with -Deep)
    if ($Deep) {
        if (-not $trackedListAvailable -and -not $ForceUntrackedCheck) {
            Write-Host "      Skipping patch backup purge (git tracked-file list unavailable; pass -ForceUntrackedCheck to override)." -ForegroundColor Yellow
        } else {
            $patchBackup = Join-Path $workspaceRoot "python\.patches_backup"
            if (Test-Path -LiteralPath $patchBackup) {
                Remove-DirectorySafe -DirPath $patchBackup | Out-Null
                Write-Host "      Purged patch rollback backups." -ForegroundColor Gray
            }
        }
    }
} else {
    Write-Host "[3/5] Skipping deep pruning (run with -Deep to prune unused Babel locales & pip cache)." -ForegroundColor Gray
}


# --- Stage 4: Dev Tools Trimming (Optional / -UninstallDev) ---
if ($UninstallDev) {
    if (-not $trackedListAvailable -and -not $ForceUntrackedCheck) {
        Write-Host "[4/5] Skipping dev tools trimming (git tracked-file list unavailable; pass -ForceUntrackedCheck to override)." -ForegroundColor Yellow
    } else {
        Write-Host "[4/5] Removing optional development tools..." -ForegroundColor Yellow
        if (Test-Path -LiteralPath $pythonExe) {
            Write-Host "      Uninstalling pyrefly and ruff..." -ForegroundColor Gray
            & $pythonExe -m pip uninstall -y pyrefly ruff --quiet 2>$null
            if ($LASTEXITCODE -ne 0) {
                Write-Host "      [WARN] pip uninstall exited with code $LASTEXITCODE." -ForegroundColor Yellow
            }
            foreach ($devExeName in @("pyrefly.exe", "ruff.exe")) {
                $devExe = Join-Path $workspaceRoot ("python\Scripts\" + $devExeName)
                if (Test-Path -LiteralPath $devExe) {
                    Remove-FileSafe -FilePath $devExe | Out-Null
                }
            }
        }
    }
} else {
    Write-Host "[4/5] Skipping dev tools trimming (run with -UninstallDev to uninstall pyrefly and ruff)." -ForegroundColor Gray
}


# --- Stage 5: Git Optimization (Optional / -GitGc) ---
if ($GitGc) {
    Write-Host "[5/5] Compacting git object database (git gc)..." -ForegroundColor Yellow
    $gitCmd = Get-Command "git" -ErrorAction SilentlyContinue
    if ($gitCmd) {
        & $gitCmd.Source "-C" $workspaceRoot "gc" "--prune=now" "--aggressive" "--quiet"
        if ($LASTEXITCODE -ne 0) {
            Write-Host "      [WARN] git gc failed with exit code $LASTEXITCODE." -ForegroundColor Yellow
        } else {
            Write-Host "      Git repository compacted." -ForegroundColor Gray
        }
    }
} else {
    Write-Host "[5/5] Skipping Git optimization (run with -GitGc to compact .git repository)." -ForegroundColor Gray
}

# --- Summary ---
$freedMB = [math]::Round($freedBytes / 1MB, 2)
Write-Host ""
Write-Host "================================================" -ForegroundColor Green
Write-Host "Cache & Storage Optimization Complete!" -ForegroundColor Green
Write-Host "================================================" -ForegroundColor Green
Write-Host "Cleaned directories : $cleanedDirsCount" -ForegroundColor Green
Write-Host "Cleaned files       : $cleanedFilesCount" -ForegroundColor Green
Write-Host "Preserved (tracked) : $skippedTrackedCount" -ForegroundColor Gray
if ($failedDeleteCount -gt 0) {
    Write-Host "Failed deletions    : $failedDeleteCount" -ForegroundColor Yellow
}
Write-Host "Freed disk space    : $freedMB MB" -ForegroundColor Green
Write-Host ""
Write-Host "Runtime will automatically regenerate required bytecode on-demand." -ForegroundColor Cyan
