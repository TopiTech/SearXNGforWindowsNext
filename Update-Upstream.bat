@echo off
setlocal EnableExtensions

REM Usage:
REM   Update-Upstream.bat
REM   Update-Upstream.bat master
REM   Update-Upstream.bat <full-40-char-commit-sha>
REM Note: Shallow fetch (--depth 1) may reject abbreviated SHAs on GitHub.

cd /d "%~dp0"
set "SYNC_SCRIPT=%~dp0tools\sync-upstream.ps1"
set "SYNC_REF=%~1"
if not defined SYNC_REF set "SYNC_REF=master"

set "PS_EXE=pwsh"
where pwsh >nul 2>&1 || set "PS_EXE=powershell"
"%PS_EXE%" -NoProfile -ExecutionPolicy Bypass -Command "try { $global:LASTEXITCODE = 0; & $env:SYNC_SCRIPT -Ref $env:SYNC_REF -CleanTemp; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; exit 0 } catch { Write-Error $_; exit 1 }"

if errorlevel 1 (
    echo.
    echo Update failed.
    exit /b 1
)

echo.
echo Update completed successfully.
exit /b 0
