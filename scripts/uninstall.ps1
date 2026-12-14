# GeminiDock for Windows Uninstaller (PowerShell 5.1 compatible)
$ErrorActionPreference = "Stop"

$InstallRoot = Join-Path $env:LOCALAPPDATA "geminidock"
$AppDir = Join-Path $InstallRoot "app"
$VenvDir = Join-Path $InstallRoot "venv"
$BinDir = Join-Path $InstallRoot "bin"
$StateDir = Join-Path $InstallRoot "state"

if (-not (Test-Path $InstallRoot)) {
    Write-Host "GeminiDock is not installed at $InstallRoot."
    exit 0
}

Write-Host "Removing program files, venv, and CLI shims..." -ForegroundColor Cyan
foreach ($dir in @($AppDir, $VenvDir, $BinDir)) {
    if (Test-Path $dir) {
        Remove-Item -Path $dir -Recurse -Force
    }
}

$Confirm = Read-Host "Also delete user state, logs, and selectors.json at $StateDir? (y/N)"
if ($Confirm -eq "y" -or $Confirm -eq "Y") {
    if (Test-Path $StateDir) {
        Remove-Item -Path $StateDir -Recurse -Force
    }
    if (Test-Path $InstallRoot) {
        Remove-Item -Path $InstallRoot -Recurse -Force
    }
    Write-Host "All GeminiDock files and user data removed." -ForegroundColor Green
} else {
    Write-Host "Program files removed; user data preserved at $StateDir." -ForegroundColor Green
}
