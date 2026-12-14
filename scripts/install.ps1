# GeminiDock for Windows Installer (Windows PowerShell 5.1 compatible)
# Installs isolated venv + CLI/MCP shims under %LOCALAPPDATA%\geminidock
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$InstallRoot = Join-Path $env:LOCALAPPDATA "geminidock"
$AppDir = Join-Path $InstallRoot "app"
$VenvDir = Join-Path $InstallRoot "venv"
$BinDir = Join-Path $InstallRoot "bin"
$StateDir = Join-Path $InstallRoot "state"

Write-Host "[1/5] Checking Python 3.9+..." -ForegroundColor Cyan
$PythonExe = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $PythonExe) {
    Write-Error "Python 3.9+ not found in PATH. Install Python from https://www.python.org/downloads/windows/ first."
    exit 1
}
& $PythonExe --version
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[2/5] Copying program files to $AppDir..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $AppDir, $BinDir, $StateDir | Out-Null
Copy-Item -Path (Join-Path $RepoRoot "geminidock_win") -Destination $AppDir -Recurse -Force
Copy-Item -Path (Join-Path $RepoRoot "geminidock.py") -Destination $AppDir -Force
Copy-Item -Path (Join-Path $RepoRoot "requirements-win.txt") -Destination $AppDir -Force

Write-Host "[3/5] Creating isolated venv and installing Windows UIA COM packages..." -ForegroundColor Cyan
if (-not (Test-Path (Join-Path $VenvDir "Scripts\python.exe"))) {
    & $PythonExe -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
& $VenvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $VenvPython -m pip install -r (Join-Path $AppDir "requirements-win.txt")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[4/5] Writing CLI & MCP wrapper shims in $BinDir..." -ForegroundColor Cyan
$CliCmd = "@echo off`r`nsetlocal`r`nset PYTHONUTF8=1`r`nset PYTHONPATH=$AppDir`r`n`"$VenvPython`" -m geminidock_win.runner %*`r`n"
$McpCmd = "@echo off`r`nsetlocal`r`nset PYTHONUTF8=1`r`nset PYTHONPATH=$AppDir`r`n`"$VenvPython`" -m geminidock_win.mcp_server %*`r`n"
Set-Content -Path (Join-Path $BinDir "geminidock.cmd") -Value $CliCmd -Encoding ASCII
Set-Content -Path (Join-Path $BinDir "geminidock-mcp.cmd") -Value $McpCmd -Encoding ASCII

Write-Host "[5/5] Adding $BinDir to User PATH..." -ForegroundColor Cyan
$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($UserPath -notlike "*$BinDir*") {
    $NewPath = if ($UserPath) { "$UserPath;$BinDir" } else { $BinDir }
    [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
    Write-Host "Added $BinDir to User PATH (reopen terminal to pick up)." -ForegroundColor Green
}

Write-Host ""
Write-Host "GeminiDock for Windows installed successfully!" -ForegroundColor Green
Write-Host "  CLI : $BinDir\geminidock.cmd"
Write-Host "  MCP : $BinDir\geminidock-mcp.cmd"
Write-Host "  Data: $StateDir"
Write-Host ""
Write-Host "Next step: Launch Gemini for Windows, then run:" -ForegroundColor Yellow
Write-Host "  powershell -ExecutionPolicy Bypass -File scripts\doctor.ps1"
