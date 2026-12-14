# GeminiDock for Windows Doctor & UIA Inspector (PowerShell 5.1 compatible)
$ErrorActionPreference = "Stop"

$InstallRoot = Join-Path $env:LOCALAPPDATA "geminidock"
$BinCmd = Join-Path $InstallRoot "bin\geminidock.cmd"

if (-not (Test-Path $BinCmd)) {
    Write-Error "geminidock is not installed yet. Run scripts\install.ps1 first."
    exit 1
}

Write-Host "=== Running GeminiDock Doctor ===" -ForegroundColor Cyan
& $BinCmd doctor
$DoctorExit = $LASTEXITCODE

Write-Host ""
Write-Host "=== Dumping Gemini Desktop UIA Control Tree (depth=30) ===" -ForegroundColor Cyan
& $BinCmd inspect --depth 30
$InspectExit = $LASTEXITCODE

if ($DoctorExit -ne 0) {
    Write-Host ""
    Write-Host "Doctor exited with code $DoctorExit. Ensure Gemini for Windows is open and signed in." -ForegroundColor Yellow
    exit $DoctorExit
}
exit $InspectExit
