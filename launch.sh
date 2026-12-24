#!/usr/bin/env bash
# BULLIONYX one-command supervisor.
# Starts MT5 (Wine) + mt5linux RPyC bridge + RAG API + trading dashboard
# + optional MCP connector, performs preflight, then starts the autonomous trader.
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

PYTHON="$ROOT/.venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then PYTHON="$(command -v python3 || true)"; fi
if [[ -z "$PYTHON" || ! -x "$PYTHON" ]]; then
  echo "BULLIONYX: Python not found. Create the project .venv and install requirements.txt." >&2
  exit 1
fi
if [[ -x "$ROOT/.venv/bin/gie" ]]; then
  GIE_CMD=("$ROOT/.venv/bin/gie")
else
  GIE_CMD=("$PYTHON" -m gie)
fi
export PATH="$ROOT/.venv/bin:$PATH"

RUNTIME="$ROOT/data/runtime"
PID_DIR="$RUNTIME/pids"
LOG_DIR="$RUNTIME/logs"
mkdir -p "$PID_DIR" "$LOG_DIR" "$ROOT/data/overnight"

# Read only the requested key from .env. Never source .env as shell code.
cfg() {
  local key="$1"
  local current="${!key:-}"
  if [[ -n "$current" ]]; then printf '%s' "$current"; return 0; fi
  "$PYTHON" - "$ROOT/.env" "$key" 2>/dev/null <<'PY' || true
import sys
try:
    from dotenv import dotenv_values
    values = dotenv_values(sys.argv[1])
    value = values.get(sys.argv[2], "")
    if value is not None:
        print(value)
except Exception:
    pass
PY
}

truthy() {
  case "${1,,}" in 1|true|yes|on) return 0 ;; *) return 1 ;; esac
}

MT5_HOST="$(cfg MT5_LINUX_HOST)"; MT5_HOST="${MT5_HOST:-127.0.0.1}"
MT5_PORT="$(cfg MT5_LINUX_PORT)"; MT5_PORT="${MT5_PORT:-18812}"
DB_HOST="$("$PYTHON" - "$ROOT/.env" <<'PY'
import os, sys
from urllib.parse import urlparse
try:
    from dotenv import dotenv_values
    raw = os.environ.get("DATABASE_URL") or dotenv_values(sys.argv[1]).get("DATABASE_URL") or "postgresql://localhost:5434/gie"
    parsed = urlparse(raw)
    print(parsed.hostname or "127.0.0.1")
except Exception:
    print("127.0.0.1")
PY
)"
DB_PORT="$("$PYTHON" - "$ROOT/.env" <<'PY'
import os, sys
from urllib.parse import urlparse
try:
    from dotenv import dotenv_values
    raw = os.environ.get("DATABASE_URL") or dotenv_values(sys.argv[1]).get("DATABASE_URL") or "postgresql://localhost:5434/gie"
    parsed = urlparse(raw)
    print(parsed.port or 5432)
except Exception:
    print(5434)
PY
)"
START_POSTGRES="$(cfg BULLIONYX_START_POSTGRES)"; START_POSTGRES="${START_POSTGRES:-true}"
WINEPREFIX_CFG="$(cfg WINEPREFIX)"
MT5_TERMINAL_PATH="$(cfg MT5_TERMINAL_PATH)"
MT5_SERVER_EXE="$(cfg MT5_SERVER_EXE)"
MT5_LINUX_LAUNCHER_PATH="$(cfg MT5_LINUX_LAUNCHER_PATH)"
DASHBOARD_HOST="$(cfg BULLIONYX_DASHBOARD_HOST)"; DASHBOARD_HOST="${DASHBOARD_HOST:-127.0.0.1}"
DASHBOARD_PORT="$(cfg BULLIONYX_DASHBOARD_PORT)"; DASHBOARD_PORT="${DASHBOARD_PORT:-8001}"
RAG_HOST="$(cfg BULLIONYX_RAG_HOST)"; RAG_HOST="${RAG_HOST:-127.0.0.1}"
RAG_PORT="$(cfg BULLIONYX_RAG_PORT)"; RAG_PORT="${RAG_PORT:-8000}"
MCP_HOST="$(cfg BULLIONYX_MCP_HOST)"; MCP_HOST="${MCP_HOST:-127.0.0.1}"
MCP_PORT="$(cfg BULLIONYX_MCP_PORT)"; MCP_PORT="${MCP_PORT:-8765}"
START_RAG="$(cfg BULLIONYX_START_RAG_API)"; START_RAG="${START_RAG:-true}"
START_MCP="$(cfg BULLIONYX_START_MCP)"
MCP_USER="$(cfg BULLIONYX_OAUTH_USERNAME)"
MCP_PASSWORD="$(cfg BULLIONYX_OAUTH_PASSWORD)"
if [[ -z "$START_MCP" ]]; then
  if [[ -n "$MCP_USER" && -n "$MCP_PASSWORD" ]]; then START_MCP=true; else START_MCP=false; fi
fi
WINEPREFIX_VALUE="${WINEPREFIX:-$WINEPREFIX_CFG}"

usage() {
  cat <<'EOF'
BULLIONYX launcher

  ./launch.sh                       Start the complete stack and a 5-hour demo trial
  ./launch.sh start --hours 5       Start with an explicit session duration
  ./launch.sh start --hours 0       Run until an orderly owner stop
  ./launch.sh stop                  Gracefully stop the trader, then local services
  ./launch.sh status                Show service and trader status
  ./launch.sh logs [service]        Follow logs (trader, dashboard, rag-api, mcp, mt5-bridge)

Options for start:
  --hours N             Trial length in hours (default: 5)
  --poll-seconds N      Trader polling interval (default: 10)
  --no-rag              Do not start the local RAG API
  --with-mcp            Start the OAuth-protected MCP connector
  --no-mcp              Do not start the MCP connector

MT5 path settings (recommended in .env):
  MT5_TERMINAL_PATH=/path/to/terminal64.exe
  MT5_SERVER_EXE=/path/to/mt5server.exe
  MT5_LINUX_LAUNCHER_PATH=/path/to/project/mt5-launcher.sh  (optional override)
  WINEPREFIX=/path/to/wine/prefix
EOF
}

port_open() {
  "$PYTHON" - "$1" "$2" <<'PY'
import socket, sys
try:
    with socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=0.7):
        raise SystemExit(0)
except OSError:
    raise SystemExit(1)
PY
}

http_ready() {
  "$PYTHON" - "$1" <<'PY'
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=2) as response:
        raise SystemExit(0 if 200 <= response.status < 400 else 1)
except Exception:
    raise SystemExit(1)
PY
}

wait_for_port() {
  local host="$1" port="$2" seconds="${3:-30}"
  local elapsed=0
  while (( elapsed < seconds * 2 )); do
    if port_open "$host" "$port"; then return 0; fi
    sleep 0.5
    ((elapsed+=1))
  done
  return 1
}

start_database() {
  echo "BULLIONYX: checking PostgreSQL at $DB_HOST:$DB_PORT..."
  if port_open "$DB_HOST" "$DB_PORT"; then
    echo "  PostgreSQL: available"
    return 0
  fi
  if [[ "$DB_HOST" == "localhost" || "$DB_HOST" == "127.0.0.1" || "$DB_HOST" == "::1" ]]; then
    if [[ "$DB_PORT" != "5434" ]]; then
      echo "Docker Compose exposes BULLIONYX PostgreSQL on host port 5434, but DATABASE_URL points to $DB_PORT." >&2
      echo "Start your configured PostgreSQL instance or change DATABASE_URL to the Compose port." >&2
      return 1
    fi
    if ! truthy "$START_POSTGRES"; then
      echo "PostgreSQL is not listening and BULLIONYX_START_POSTGRES=false." >&2
      return 1
    fi
    if ! command -v docker >/dev/null 2>&1; then
      echo "PostgreSQL is unavailable and Docker was not found. Start PostgreSQL or install Docker." >&2
      return 1
    fi
    echo "  PostgreSQL: starting Docker Compose service..."
    docker compose up -d postgres
    if ! wait_for_port "$DB_HOST" "$DB_PORT" 60; then
      echo "PostgreSQL did not become ready at $DB_HOST:$DB_PORT." >&2
      docker compose logs --tail=40 postgres >&2 || true
      return 1
    fi
    echo "  PostgreSQL: ready"
    return 0
  fi
  echo "Remote PostgreSQL $DB_HOST:$DB_PORT is unavailable." >&2
  return 1
}

pid_alive() {
  [[ -f "$1" ]] || return 1
  local pid
  pid="$(cat "$1" 2>/dev/null || true)"
  [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null
}

start_service() {
  local name="$1" host="$2" port="$3"; shift 3
  local pidfile="$PID_DIR/$name.pid"
  local logfile="$LOG_DIR/$name.log"

  if pid_alive "$pidfile"; then
    echo "  $name: already running (PID $(cat "$pidfile"))"
    return 0
  fi
  rm -f "$pidfile"

  if [[ "$port" != "0" ]] && port_open "$host" "$port"; then
    printf 'external\n' > "$pidfile"
    echo "  $name: already available at $host:$port (left running; not owned by launcher)"
    return 0
  fi

  echo "  $name: starting..."
  (
    cd "$ROOT"
    setsid "$@" </dev/null >>"$logfile" 2>&1 &
    echo $! > "$pidfile"
  )

  local pid
  pid="$(cat "$pidfile")"
  sleep 1
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "  $name: failed to stay running. Recent log:"
    tail -n 35 "$logfile" 2>/dev/null || true
    rm -f "$pidfile"
    return 1
  fi

  if [[ "$port" != "0" ]]; then
    if ! wait_for_port "$host" "$port" 35; then
      echo "  $name: did not open $host:$port. Recent log:"
      tail -n 35 "$logfile" 2>/dev/null || true
      stop_service "$name"
      return 1
    fi
  fi
  echo "  $name: running (PID $pid)"
}

find_mt5_terminal() {
  if [[ -n "$MT5_TERMINAL_PATH" && -f "$MT5_TERMINAL_PATH" ]]; then
    printf '%s' "$MT5_TERMINAL_PATH"; return 0
  fi
  local prefix="${WINEPREFIX_VALUE:-$HOME/.wine}"
  local candidates=(
    "$prefix/drive_c/Program Files/MetaTrader 5/terminal64.exe"
    "$prefix/drive_c/Program Files/MetaTrader 5/terminal.exe"
    "$prefix/drive_c/Program Files (x86)/MetaTrader 5/terminal.exe"
    "$HOME/MetaTrader 5/terminal64.exe"
    "$HOME/mt5/terminal64.exe"
    "$ROOT/MetaTrader 5/terminal64.exe"
    "$ROOT/mt5/terminal64.exe"
    "$ROOT/mt5_terminal/terminal64.exe"
    "$ROOT/mt5_agent/terminal64.exe"
  )
  local candidate
  for candidate in "${candidates[@]}"; do
    if [[ -f "$candidate" ]]; then printf '%s' "$candidate"; return 0; fi
  done

  # Project-local installs are common with portable Wine/MT5 bundles.
  # Avoid crawling virtual environments, Git metadata and runtime data.
  if [[ -d "$ROOT" ]]; then
    candidate="$(find -L "$ROOT" -type d \( -name .git -o -name .venv -o -name __pycache__ -o -name node_modules -o -name data \) -prune -o -type f \( -iname 'terminal64.exe' -o -iname 'terminal.exe' \) -print -quit 2>/dev/null || true)"
    if [[ -n "$candidate" ]]; then printf '%s' "$candidate"; return 0; fi
  fi
  return 1
}

find_mt5_server() {
  if [[ -n "$MT5_SERVER_EXE" && -f "$MT5_SERVER_EXE" ]]; then
    printf '%s' "$MT5_SERVER_EXE"; return 0
  fi
  local dir candidate
  for dir in "$ROOT" "$HOME/mt5linux" "$HOME/Downloads" "$HOME/.local/share/mt5linux" "$HOME/.wine"; do
    [[ -d "$dir" ]] || continue
    candidate="$(find -L "$dir" \
      \( -type d \( -name .git -o -name node_modules -o -name data \) -prune \) -o \
      \( -type f -iname 'mt5server.exe' -print -quit \) 2>/dev/null || true)"
    if [[ -n "$candidate" ]]; then printf '%s' "$candidate"; return 0; fi
  done
  return 1
}

# Find a project-owned MT5 bridge launcher. Local launcher files may be
# untracked, so discovery happens on the user's machine at runtime rather than
# relying on a hard-coded repository manifest.
find_mt5_project_launcher() {
  if [[ -n "$MT5_LINUX_LAUNCHER_PATH" && -f "$MT5_LINUX_LAUNCHER_PATH" ]]; then
    printf '%s' "$MT5_LINUX_LAUNCHER_PATH"
    return 0
  fi

  # Use Python's os.walk instead of a deeply nested find expression. This
  # searches project-local, possibly untracked files and safely prunes runtime
  # folders. Only files that look like executable MT5 bridge launchers qualify.
  "$PYTHON" - "$ROOT" <<'PY'
import os
import re
import shutil
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
search_roots = [
    root / "mt5_agent",
    root / "mt5",
    root / "mt5linux",
    root / "scripts",
    root,
]
skip_dirs = {".git", ".venv", "venv", "data", "node_modules", "__pycache__", ".pytest_cache"}
bridge_code = re.compile(
    r"(mt5server(?:\.exe)?|rpyc(?:\.utils\.server)?|"
    r"ThreadedServer|OneShotServer|MT5_LINUX_PORT|"
    r"MT5_PORT|18812|wine[^\n]{0,120}(?:terminal|meta.?trader))",
    re.IGNORECASE,
)
mt5_name = re.compile(r"(?:mt5|metatrader)", re.IGNORECASE)
generic_agent_names = {
    "launch.py", "launcher.py", "__main__.py", "start.py", "start_agent.py",
    "run.py", "run_agent.py", "server.py", "main.py", "agent.py",
}

seen = set()
for scan_root in search_roots:
    if not scan_root.is_dir():
        continue
    for current, dirnames, filenames in os.walk(scan_root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        current_path = Path(current)
        try:
            depth = len(current_path.relative_to(scan_root).parts)
        except ValueError:
            dirnames[:] = []
            continue
        if depth >= 5:
            dirnames[:] = []

        for filename in sorted(filenames):
            path = (current_path / filename).resolve()
            if path in seen or path == (root / "launch.sh").resolve():
                continue
            seen.add(path)

            suffix = path.suffix.lower()
            if suffix not in {".sh", ".py", ".ps1"}:
                continue
            if suffix == ".ps1" and shutil.which("pwsh") is None:
                continue

            lower_name = filename.lower()
            in_mt5_agent = (root / "mt5_agent") in path.parents
            if suffix == ".py":
                if not (mt5_name.search(filename) or (in_mt5_agent and lower_name in generic_agent_names)):
                    continue
            elif suffix == ".sh":
                if not (mt5_name.search(filename) or (in_mt5_agent and lower_name in {"launch.sh", "start.sh", "run.sh"})):
                    continue
            elif suffix == ".ps1":
                if not mt5_name.search(filename):
                    continue

            try:
                if path.stat().st_size > 512_000:
                    continue
                source = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if bridge_code.search(source):
                print(path)
                raise SystemExit(0)

raise SystemExit(1)
PY
}

start_project_mt5_launcher() {
  local launcher="$1"
  local relative="${launcher#"$ROOT"/}"
  echo "  MT5 bridge: using project launcher ($relative)"

  local -a env_args=(
    "MT5_LINUX_HOST=$MT5_HOST"
    "MT5_LINUX_PORT=$MT5_PORT"
    "MT5_HOST=$MT5_HOST"
    "MT5_PORT=$MT5_PORT"
    "MT5_TERMINAL_PATH=$MT5_TERMINAL_PATH"
    "MT5_SERVER_EXE=$MT5_SERVER_EXE"
    "WINEPREFIX=$WINEPREFIX_VALUE"
  )

  case "$launcher" in
    *.sh)
      start_service mt5-bridge 0 0 env "${env_args[@]}" bash "$launcher" || return 1
      ;;
    *.py)
      # Run package entry points as modules so relative imports keep working.
      case "$launcher" in
        "$ROOT"/mt5_agent/__main__.py)
          start_service mt5-bridge 0 0 env "${env_args[@]}" "$PYTHON" -m mt5_agent || return 1
          ;;
        "$ROOT"/mt5_agent/*.py)
          local module_path="${launcher#"$ROOT"/}"
          module_path="${module_path%.py}"
          module_path="${module_path//\//.}"
          start_service mt5-bridge 0 0 env "${env_args[@]}" "$PYTHON" -m "$module_path" || return 1
          ;;
        *)
          start_service mt5-bridge 0 0 env "${env_args[@]}" "$PYTHON" "$launcher" || return 1
          ;;
      esac
      ;;
    *.ps1)
      if ! command -v pwsh >/dev/null 2>&1; then
        echo "Detected project PowerShell launcher but pwsh is not installed: $launcher" >&2
        return 1
      fi
      start_service mt5-bridge 0 0 env "${env_args[@]}" pwsh -NoLogo -NoProfile -File "$launcher" || return 1
      ;;
    *)
      echo "Unsupported MT5 launcher format: $launcher" >&2
      return 1
      ;;
  esac

  if ! wait_for_port "$MT5_HOST" "$MT5_PORT" 35; then
    echo "Project MT5 launcher did not open $MT5_HOST:$MT5_PORT." >&2
    tail -n 55 "$LOG_DIR/mt5-bridge.log" 2>/dev/null || true
    stop_service mt5-bridge
    return 1
  fi
  echo "  MT5 bridge: listening at $MT5_HOST:$MT5_PORT"
}

start_mt5_stack() {
  echo "BULLIONYX: preparing MetaTrader 5..."
  local terminal server
  terminal="$(find_mt5_terminal || true)"
  if [[ -n "$terminal" ]]; then MT5_TERMINAL_PATH="$terminal"; fi
  if pgrep -fi 'terminal64\.exe|terminal\.exe' >/dev/null 2>&1; then
    echo "  MT5 terminal: an instance is already running"
  else
    if [[ -n "$terminal" ]]; then
      if ! command -v wine >/dev/null 2>&1; then
        echo "Wine is required to launch $terminal; install Wine or start MT5 manually." >&2
        return 1
      fi
      if [[ -n "$WINEPREFIX_VALUE" ]]; then
        start_service mt5-terminal 0 0 env WINEPREFIX="$WINEPREFIX_VALUE" wine "$terminal" || return 1
      else
        start_service mt5-terminal 0 0 wine "$terminal" || return 1
      fi
      echo "  MT5 terminal: started; allow it to finish logging in to the configured demo account"
    elif port_open "$MT5_HOST" "$MT5_PORT"; then
      echo "  MT5 terminal: path not configured; an existing bridge is available, assuming MT5 is already open"
    else
      echo "MT5_TERMINAL_PATH is not set and MetaTrader 5 could not be found." >&2
      echo "Add MT5_TERMINAL_PATH=/absolute/path/to/terminal64.exe to .env." >&2
      return 1
    fi
  fi

  if port_open "$MT5_HOST" "$MT5_PORT"; then
    echo "  MT5 bridge: already listening at $MT5_HOST:$MT5_PORT"
    return 0
  fi

  server="$(find_mt5_server || true)"
  if [[ -z "$server" ]]; then
    local project_launcher
    project_launcher="$(find_mt5_project_launcher || true)"
    if [[ -n "$project_launcher" ]]; then
      start_project_mt5_launcher "$project_launcher"
      return $?
    fi
    echo "No MT5 bridge executable or project launcher was detected." >&2
    echo "Searched the project MT5 directories (mt5_agent/, mt5/, mt5linux/, scripts/)." >&2
    echo "You can set MT5_LINUX_LAUNCHER_PATH in .env to the existing project launcher." >&2
    echo "The launcher must start the RPyC bridge and listen on $MT5_HOST:$MT5_PORT." >&2
    return 1
  fi
  if ! command -v wine >/dev/null 2>&1; then
    echo "Wine is required to launch mt5server.exe." >&2
    return 1
  fi
  if [[ -n "$WINEPREFIX_VALUE" ]]; then
    start_service mt5-bridge 0 0 env WINEPREFIX="$WINEPREFIX_VALUE" wine "$server" --port "$MT5_PORT" || return 1
  else
    start_service mt5-bridge 0 0 wine "$server" --port "$MT5_PORT" || return 1
  fi
  if ! wait_for_port "$MT5_HOST" "$MT5_PORT" 35; then
    echo "MT5 RPyC bridge did not open $MT5_HOST:$MT5_PORT." >&2
    tail -n 45 "$LOG_DIR/mt5-bridge.log" 2>/dev/null || true
    stop_service mt5-bridge
    return 1
  fi
  echo "  MT5 bridge: listening at $MT5_HOST:$MT5_PORT"
}

run_preflight() {
  local logfile="$LOG_DIR/preflight.log"
  echo "BULLIONYX: running non-trading preflight..."
  if "$PYTHON" "$ROOT/scripts/run_xauusd_5h_demo.py" --preflight-only >"$logfile" 2>&1; then
    tail -n 12 "$logfile"
    echo "  Preflight: PASSED (no order was submitted)"
    return 0
  fi
  echo "Preflight failed. The autonomous trader will NOT be started."
  tail -n 55 "$logfile" >&2
  return 1
}

start_stack() {
  local hours="$1" poll="$2" start_rag="$3" start_mcp="$4"
  mkdir -p "$PID_DIR" "$LOG_DIR"
  exec 9>"$RUNTIME/launcher.lock"
  if ! flock -n 9; then
    echo "Another launch.sh start/stop operation is already running." >&2
    return 1
  fi

  echo
  echo "BULLIONYX — starting complete XAUUSD demo stack"
  echo "  Trial duration: ${hours} hours"
  echo "  Dashboard: http://${DASHBOARD_HOST}:${DASHBOARD_PORT}/"
  echo "  AI Trader: http://${DASHBOARD_HOST}:${DASHBOARD_PORT}/ai"
  echo

  start_mt5_stack || return 1
  start_database || return 1

  if truthy "$start_rag"; then
    start_service rag-api "$RAG_HOST" "$RAG_PORT" "${GIE_CMD[@]}" serve --host "$RAG_HOST" --port "$RAG_PORT" || return 1
  fi
  start_service dashboard "$DASHBOARD_HOST" "$DASHBOARD_PORT" "${GIE_CMD[@]}" trade-dashboard --host "$DASHBOARD_HOST" --port "$DASHBOARD_PORT" || return 1

  if truthy "$start_mcp"; then
    if [[ -z "$MCP_USER" || -z "$MCP_PASSWORD" ]]; then
      echo "  MCP: skipped — set BULLIONYX_OAUTH_USERNAME and BULLIONYX_OAUTH_PASSWORD in .env"
    else
      start_service mcp "$MCP_HOST" "$MCP_PORT" "$PYTHON" -m gie.mcp_server || return 1
    fi
  else
    echo "  MCP: not requested (set BULLIONYX_START_MCP=true to include it)"
  fi

  # Check the dashboard is actually serving before running any demo preflight.
  if ! http_ready "http://$DASHBOARD_HOST:$DASHBOARD_PORT/health"; then
    echo "Trading dashboard health endpoint is not ready." >&2
    return 1
  fi

  run_preflight || return 1

  # A lock file is held for the full trial. Never launch a second autonomous runner.
  local pidfile="$PID_DIR/trader.pid"
  if pid_alive "$pidfile"; then
    echo "A launcher-managed trader is already running (PID $(cat "$pidfile"))." >&2
    return 1
  fi
  rm -f "$pidfile"
  start_service trader 0 0 "$PYTHON" "$ROOT/scripts/run_xauusd_5h_demo.py" --hours "$hours" --poll-seconds "$poll" || return 1
  sleep 2
  if ! pid_alive "$pidfile"; then
    echo "Trader exited during startup. Recent log:"
    tail -n 60 "$LOG_DIR/trader.log" 2>/dev/null || true
    return 1
  fi

  echo
  echo "BULLIONYX is up."
  echo "  Trading dashboard: http://$DASHBOARD_HOST:$DASHBOARD_PORT/"
  echo "  AI Trader chat:    http://$DASHBOARD_HOST:$DASHBOARD_PORT/ai"
  if truthy "$start_rag"; then echo "  Research API:      http://$RAG_HOST:$RAG_PORT/"; fi
  if truthy "$start_mcp" && [[ -n "$MCP_USER" && -n "$MCP_PASSWORD" ]]; then
    echo "  MCP endpoint:      http://$MCP_HOST:$MCP_PORT/mcp"
  fi
  echo "  Logs:              $LOG_DIR/"
  echo "  Stop:              ./launch.sh stop"
  echo
}

request_orderly_trader_stop() {
  local url="http://$DASHBOARD_HOST:$DASHBOARD_PORT/api/v1/ai/control"
  "$PYTHON" - "$url" <<'PY' 2>/dev/null || true
import json, sys, urllib.request
request = urllib.request.Request(
    sys.argv[1],
    data=json.dumps({"action": "stop_session"}).encode(),
    headers={"Content-Type": "application/json"},
    method="POST",
)
try:
    with urllib.request.urlopen(request, timeout=4) as response:
        print(response.read().decode()[:500])
except Exception as exc:
    print(f"Dashboard stop request unavailable: {exc}")
PY
}

stop_service() {
  local name="$1" pidfile="$PID_DIR/$name.pid"
  [[ -f "$pidfile" ]] || return 0
  local pid
  pid="$(cat "$pidfile" 2>/dev/null || true)"
  if [[ "$pid" == "external" ]]; then
    rm -f "$pidfile"
    echo "  $name: externally managed; left running"
    return 0
  fi
  if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
    echo "  $name: stopping (PID $pid)"
    kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    local tries=0
    while kill -0 "$pid" 2>/dev/null && (( tries < 20 )); do
      sleep 0.5; ((tries+=1))
    done
    if kill -0 "$pid" 2>/dev/null; then
      echo "  $name: did not exit after SIGTERM; sending SIGKILL"
      kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
    fi
  fi
  rm -f "$pidfile"
}

stop_stack() {
  exec 9>"$RUNTIME/launcher.lock"
  if ! flock -n 9; then
    echo "Another launch.sh start/stop operation is already running." >&2
    return 1
  fi
  echo "BULLIONYX: requesting an orderly trader shutdown..."
  if pid_alive "$PID_DIR/trader.pid"; then
    request_orderly_trader_stop
    local pid tries=0
    pid="$(cat "$PID_DIR/trader.pid")"
    while kill -0 "$pid" 2>/dev/null && (( tries < 240 )); do
      sleep 0.5; ((tries+=1))
    done
    if kill -0 "$pid" 2>/dev/null; then
      echo "Trader did not finish within 120 seconds; sending SIGINT so it can run cleanup."
      kill -INT "$pid" 2>/dev/null || true
      tries=0
      while kill -0 "$pid" 2>/dev/null && (( tries < 60 )); do
        sleep 0.5; ((tries+=1))
      done
    fi
  fi
  stop_service trader
  stop_service mcp
  stop_service dashboard
  stop_service rag-api
  stop_service mt5-bridge
  echo "BULLIONYX services stopped. MetaTrader terminal is intentionally left open for account inspection."
  echo "Review any remaining MT5 positions directly in the terminal."
}

show_status() {
  echo "BULLIONYX service status"
  local name pid host port
  for name in mt5-terminal mt5-bridge rag-api dashboard mcp trader; do
    if pid_alive "$PID_DIR/$name.pid"; then
      echo "  $name: running (PID $(cat "$PID_DIR/$name.pid"))"
    elif [[ -f "$PID_DIR/$name.pid" && "$(cat "$PID_DIR/$name.pid")" == "external" ]]; then
      echo "  $name: external service"
    else
      echo "  $name: stopped"
    fi
  done
  "$PYTHON" - "http://$DASHBOARD_HOST:$DASHBOARD_PORT/api/v1/runner/status" <<'PY' || true
import json,sys,urllib.request
try:
    with urllib.request.urlopen(sys.argv[1],timeout=3) as r:
        print("  runner:", json.dumps(json.loads(r.read().decode()), ensure_ascii=False))
except Exception as exc:
    print("  runner: unavailable ("+str(exc)+")")
PY
}

follow_logs() {
  local name="${1:-trader}"
  case "$name" in
    trader|dashboard|rag-api|mcp|mt5-terminal|mt5-bridge|preflight) ;;
    *) echo "Unknown log service: $name" >&2; exit 2 ;;
  esac
  local file="$LOG_DIR/$name.log"
  [[ "$name" == "preflight" ]] && file="$LOG_DIR/preflight.log"
  touch "$file"
  tail -n 100 -f "$file"
}

ACTION="${1:-start}"
if (($#)); then shift; fi
HOURS=5
POLL_SECONDS=10
USE_RAG="$START_RAG"
USE_MCP="$START_MCP"

if [[ "$ACTION" == "logs" ]]; then
  follow_logs "${1:-trader}"
  exit 0
fi

while (($#)); do
  case "$1" in
    --hours) HOURS="${2:?Missing value for --hours}"; shift 2 ;;
    --poll-seconds) POLL_SECONDS="${2:?Missing value for --poll-seconds}"; shift 2 ;;
    --no-rag) USE_RAG=false; shift ;;
    --with-mcp) USE_MCP=true; shift ;;
    --no-mcp) USE_MCP=false; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

case "$ACTION" in
  start)
    if ! [[ "$HOURS" =~ ^[0-9]+([.][0-9]+)?$ ]] || ! awk "BEGIN{exit !($HOURS>=0 && $HOURS<=168)}"; then
      echo "--hours must be between 0 and 168." >&2; exit 2
    fi
    if ! [[ "$POLL_SECONDS" =~ ^[0-9]+([.][0-9]+)?$ ]] || ! awk "BEGIN{exit !($POLL_SECONDS>=1 && $POLL_SECONDS<=60)}"; then
      echo "--poll-seconds must be between 1 and 60." >&2; exit 2
    fi
    start_stack "$HOURS" "$POLL_SECONDS" "$USE_RAG" "$USE_MCP"
    ;;
  stop) stop_stack ;;
  restart) stop_stack; start_stack "$HOURS" "$POLL_SECONDS" "$USE_RAG" "$USE_MCP" ;;
  status) show_status ;;
  logs) follow_logs "${1:-trader}" ;;
  -h|--help|help) usage ;;
  *) echo "Unknown action: $ACTION" >&2; usage >&2; exit 2 ;;
esac
