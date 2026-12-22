#!/usr/bin/env bash
set -euo pipefail

export WINEPREFIX="${WINEPREFIX:-$HOME/.mt5}"
export DISPLAY="${DISPLAY:-:0}"
export XAUTHORITY="${XAUTHORITY:-/run/user/$(id -u)/gdm/Xauthority}"
export WINEDEBUG="${WINEDEBUG:--all}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

if ! pgrep -f "terminal64.exe" >/dev/null 2>&1; then
  echo "Starting MetaTrader 5 terminal..."
  wine "C:\\Program Files\\MetaTrader 5\\terminal64.exe" >/dev/null 2>&1 &
  sleep 5
fi

echo "Starting MT5 RPyC SlaveService on 127.0.0.1:18812..."
exec wine "C:\\python311\\python.exe" "Z:${PROJECT_ROOT}/scripts/mt5_rpyc_server.py"
