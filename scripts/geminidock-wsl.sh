#!/usr/bin/env bash
# WSL-to-Windows bridge for GeminiDock CLI & MCP.
# Usage from WSL:
#   ./scripts/geminidock-wsl.sh doctor
#   ./scripts/geminidock-wsl.sh dispatch --dir /mnt/c/Users/me/proj --brief ./brief.md
#   ./scripts/geminidock-wsl.sh mcp
set -euo pipefail

WIN_LOCALAPPDATA="$(cmd.exe /c echo %LOCALAPPDATA% 2>/dev/null | tr -d '\r')"
WSL_BIN_DIR="$(wslpath -u "${WIN_LOCALAPPDATA}\\geminidock\\bin")"

if [[ "${1:-}" == "mcp" ]]; then
  shift
  exec "${WSL_BIN_DIR}/geminidock-mcp.cmd" "$@"
fi

ARGS=()
NEXT_IS_PATH=0
for arg in "$@"; do
  if [[ "$NEXT_IS_PATH" -eq 1 ]]; then
    if [[ "$arg" == /* ]]; then
      ARGS+=("$(wslpath -w "$arg")")
    else
      ARGS+=("$arg")
    fi
    NEXT_IS_PATH=0
    continue
  fi
  if [[ "$arg" == "--dir" || "$arg" == "--brief" ]]; then
    NEXT_IS_PATH=1
  fi
  ARGS+=("$arg")
done

exec "${WSL_BIN_DIR}/geminidock.cmd" "${ARGS[@]}"
