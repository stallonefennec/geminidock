# GeminiDock for Windows (`v0.1.0-win-mvp`)

Windows 11 port of [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock) (MIT License): turns the official **Gemini Desktop for Windows** (`Gemini.exe`, Task / Connected Folder mode) into a zero-popup background CLI and stdio MCP subagent using **pure Python + Windows UI Automation (UIA COM)**—zero C# compiler or Swift toolchain required.

## What's Included in `v0.1.0-win-mvp`

- **Pure-Python Windows UIA Helper (`geminidock_win/uia_helper.py`)**: Replaces macOS `ax_helper.swift` using `uiautomation` + `comtypes`. Supports `probe`, `inspect`, `send` (`ValuePattern` / `LegacyIAccessiblePattern` zero-focus injection + optional `--allow-focus-fallback`), `confirm` (auto-click standard `Run` / `Allow` / `运行` cards), and `status`.
- **Cross-Platform Runner (`geminidock_win/runner.py`)**: Replaces macOS-only `fcntl` with `msvcrt` (Windows) + `fcntl` (POSIX), adds automatic WSL `/mnt/c/...` ↔ Windows `C:\...` path translation, creates isolated `.gemini-task/<task_id>/` handoff folders, polls `result.md` for trailing `DONE`, and separates user state/logs into `%LOCALAPPDATA%\geminidock\state`.
- **Standard MCP Server (`geminidock_win/mcp_server.py`)**: Zero third-party deps stdio JSON-RPC server exposing `dispatch`, `followup`, `status`, and `doctor` for Antigravity, Codex, Claude Code, and Cursor.
- **PowerShell 5.1 Scripts + WSL Bridge**: `scripts/install.ps1`, `scripts/doctor.ps1`, `scripts/uninstall.ps1`, and `scripts/geminidock-wsl.sh`.

## Quick Start on Windows 11 (3 Steps)

1. **Install isolated venv & shims** (Windows PowerShell 5.1+):
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\install.ps1
   ```
2. **Launch Gemini for Windows** (sign in and connect your parent project folder in Task settings), then run **Doctor & UIA Inspector**:
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\doctor.ps1
   ```
   If Google changes a button/input label in a future `Gemini.exe` update, copy the exact `Name` / `ControlType` from `inspect` into `%LOCALAPPDATA%\geminidock\state\selectors.json`—no code edits needed.
3. **Run your first task** (from Windows or WSL):
   ```powershell
   geminidock dispatch --dir C:\Users\<you>\projects\my-app --brief examples\brief-template.md
   ```
   Or from **WSL**:
   ```bash
   ./scripts/geminidock-wsl.sh dispatch --dir /mnt/c/Users/<you>/projects/my-app --brief examples/brief-template.md
   ```

## Plug into Antigravity / Cursor / Claude Code (MCP)

Add `examples/antigravity-mcp-win.json` to your MCP config (pointing to `%LOCALAPPDATA%\geminidock\bin\geminidock-mcp.cmd`), then restart the host app.

## Local / Cloud Testing (Mock UIA Mode)

```bash
python3 -m unittest discover -s tests -v
```
