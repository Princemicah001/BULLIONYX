#!/usr/bin/env bash
# BULLIONYX one-command platform supervisor.
# Starts MT5 (Wine) + RPyC bridge + PostgreSQL + RAG API + dashboard + optional MCP.
# Autonomous trading is started/stopped explicitly inside the dashboard.
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
LAUNCH_ORIGINAL_ARGS=("$@")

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
SUPERVISOR_PID_FILE="$PID_DIR/supervisor.pid"
export BULLIONYX_SUPERVISOR_PID_FILE="$SUPERVISOR_PID_FILE"
export PYTHONUNBUFFERED=1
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
MT5_TERMINAL_EXE="$(cfg MT5_TERMINAL_EXE)"
MT5_SERVER_EXE="$(cfg MT5_SERVER_EXE)"
WINE_BIN_CFG="$(cfg WINE_BIN)"
DASHBOARD_HOST="$(cfg BULLIONYX_DASHBOARD_HOST)"; DASHBOARD_HOST="${DASHBOARD_HOST:-127.0.0.1}"
DASHBOARD_CHECK_HOST="$DASHBOARD_HOST"
case "$DASHBOARD_CHECK_HOST" in 0.0.0.0|"::"|"[::]") DASHBOARD_CHECK_HOST=127.0.0.1 ;; esac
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
WINEPREFIX_VALUE="${WINEPREFIX:-${WINEPREFIX_CFG:-$HOME/.mt5}}"
WINEPREFIX_VALUE="${WINEPREFIX_VALUE/#\~/$HOME}"
# The dashboard's supervised MT5 recovery inherits these exact manager settings.
export WINEPREFIX="$WINEPREFIX_VALUE"
export MT5_LINUX_PORT="$MT5_PORT"
if [[ -n "$WINE_BIN_CFG" ]]; then export WINE_BIN="$WINE_BIN_CFG"; fi
if [[ -n "$MT5_TERMINAL_EXE" ]]; then export MT5_TERMINAL_EXE; fi
if [[ -n "$MT5_SERVER_EXE" ]]; then export MT5_SERVER_EXE; fi

usage() {
  cat <<'EOF'
BULLIONYX launcher

  ./launch.sh                 Start the complete local platform
  ./launch.sh stop            Stop automation gracefully, then local services
  ./launch.sh status          Show service and autonomous-engine status
  ./launch.sh logs [service]  Follow service logs (dashboard, rag-api, mcp, mt5-bridge)

Autonomous trading is NOT started by this command. Open the dashboard and
explicitly select "Start Autonomous". The engine then runs continuously until
you stop it from the dashboard. The dashboard performs its own MT5, market-data,
Groq and demo-account preflight before enabling order execution.

Options:
  --no-rag              Do not start the local RAG API
  --with-mcp            Start the OAuth-protected MCP connector
  --no-mcp              Do not start the MCP connector

Sleep protection:
  BULLIONYX_KEEP_AWAKE=true (default) blocks system sleep, idle-suspend and
  lid/suspend-key handling while the foreground launcher is active.
  Set BULLIONYX_KEEP_AWAKE=false in .env to opt out explicitly.

MT5 path settings (optional in .env):
  MT5_TERMINAL_EXE=/path/to/terminal64.exe
  MT5_SERVER_EXE=/path/to/mt5server.exe
  WINEPREFIX=/path/to/wine/prefix  (default: ~/.mt5)
  WINE_BIN=/path/to/wine          (default: wine)

The project MT5 manager is scripts/mt5_bridge.py. It starts the terminal,
installs the pinned bridge server if missing, then starts the local RPyC bridge.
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
  "$PYTHON" - "$1" "${2:-30}" <<'PY'
import sys
import time
import urllib.error
import urllib.request

url = sys.argv[1]
deadline = time.monotonic() + max(1, int(sys.argv[2]))
last_error = "no response"
while time.monotonic() < deadline:
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            if 200 <= response.status < 400:
                raise SystemExit(0)
            last_error = f"HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read(1000).decode("utf-8", errors="replace")
        except Exception:
            detail = ""
        last_error = f"HTTP {exc.code}: {detail}"
    except Exception as exc:
        last_error = f"{type(exc).__name__}: {exc}"
    time.sleep(0.5)

print(f"Health check failed for {url}: {last_error}", file=sys.stderr)
raise SystemExit(1)
PY
}

wait_mt5_session() {
  local url="$1" expected_server="$2" timeout_seconds="${3:-240}"
  "$PYTHON" - "$ROOT/.env" "$url" "$expected_server" "$timeout_seconds" <<'PY'
import json
import os
import sys
import time
import urllib.error
import urllib.request

env_path, url, expected_server, timeout_seconds = sys.argv[1:]
try:
    from dotenv import dotenv_values
    values = dotenv_values(env_path)
except Exception:
    values = {}
token = os.environ.get("API_AUTH_TOKEN") or values.get("API_AUTH_TOKEN") or os.environ.get("API_READ_TOKEN") or values.get("API_READ_TOKEN")
headers = {"Authorization": f"Bearer {token}"} if token else {}
deadline = time.monotonic() + max(30, int(timeout_seconds))
last_signature = None
last_body = {}
while time.monotonic() < deadline:
    try:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=42) as response:
            body = json.loads(response.read().decode("utf-8"))
        last_body = body if isinstance(body, dict) else {}
        required_fields = (
            "session_ready",
            "login_verified",
            "terminal_connected",
            "account_server_verified",
            "market_data_verified",
        )
        missing_fields = [field for field in required_fields if field not in last_body]
        if missing_fields:
            print(
                "Dashboard connection endpoint is outdated/incomplete; missing "
                + ", ".join(missing_fields)
                + ". Stop the old dashboard process and restart BULLIONYX.",
                file=sys.stderr,
                flush=True,
            )
            raise SystemExit(2)
        signature = (
            last_body.get("status"),
            last_body.get("session_ready"),
            last_body.get("terminal_connected"),
            last_body.get("account_server_verified"),
            last_body.get("market_data_verified"),
            last_body.get("last_error"),
        )
        if signature != last_signature:
            print(
                "MT5 synchronization: "
                f"status={signature[0]} session_ready={signature[1]} "
                f"terminal={signature[2]} server_verified={signature[3]} "
                f"XAUUSD_feed={signature[4]} "
                f"detail={signature[5] or 'waiting for login/data'}",
                flush=True,
            )
            last_signature = signature
        account = last_body.get("account") or {}
        actual_server = str(account.get("server") or "").strip()
        if (
            last_body.get("session_ready") is True
            and last_body.get("login_verified") is True
            and last_body.get("terminal_connected") is True
            and last_body.get("account_server_verified") is True
            and last_body.get("market_data_verified") is True
            and actual_server.casefold() == expected_server.strip().casefold()
        ):
            market = last_body.get("market") or {}
            print(
                "MT5 LOGIN CONFIRMED — account ****"
                f"{account.get('login_suffix', '????')} | {actual_server} | "
                f"{market.get('symbol', 'XAUUSD')} bid={market.get('bid')} ask={market.get('ask')} | "
                f"terminal={((last_body.get('terminal') or {}).get('name') or 'MetaTrader 5')}",
                flush=True,
            )
            print("MT5 terminal, demo account and live XAUUSD data are linked to the dashboard.", flush=True)
            if not last_body.get("trading_ready"):
                print(
                    "MT5 is synchronized, but unattended execution remains blocked: "
                    + str(last_body.get("last_error") or "one or more execution safety checks failed"),
                    flush=True,
                )
            raise SystemExit(0)
    except urllib.error.HTTPError as exc:
        detail = exc.read(500).decode("utf-8", errors="replace")
        print(f"MT5 synchronization API HTTP {exc.code}: {detail}", flush=True)
    except Exception as exc:
        print(f"MT5 synchronization waiting: {type(exc).__name__}: {exc}", flush=True)
    time.sleep(2)

print("MT5 did not reach verified login + terminal + XAUUSD-feed readiness before timeout.", file=sys.stderr)
print("Last connection response:", json.dumps(last_body, ensure_ascii=False)[:2000], file=sys.stderr)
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
  local postgres_pidfile="$PID_DIR/postgres.pid"
  echo "BULLIONYX: checking PostgreSQL at $DB_HOST:$DB_PORT..."
  if port_open "$DB_HOST" "$DB_PORT"; then
    printf 'external\n' > "$postgres_pidfile"
    echo "  PostgreSQL: available (already running; not owned by this launcher)"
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
    # Register ownership first so EXIT cleanup handles an interrupted compose up.
    printf 'managed\n' > "$postgres_pidfile"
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
    # Do not let detached services inherit FD 9: it carries the launcher flock,
    # which must be released when this start/stop operation exits.
    setsid "$@" 9>&- </dev/null >>"$logfile" 2>&1 &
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

find_mt5_server() {
  if [[ -n "$MT5_SERVER_EXE" && -f "$MT5_SERVER_EXE" ]]; then
    printf '%s' "$MT5_SERVER_EXE"
    return 0
  fi

  local dir candidate
  for dir in "${WINEPREFIX_VALUE}/drive_c" "$ROOT" "$HOME/.mt5" "$HOME/mt5linux" "$HOME/Downloads" "$HOME/.local/share/mt5linux"; do
    [[ -d "$dir" ]] || continue
    candidate="$(find -L "$dir" \
      \( -type d \( -name .git -o -name .venv -o -name node_modules -o -name data \) -prune \) -o \
      \( -type f -iname 'mt5server.exe' -print -quit \) 2>/dev/null || true)"
    if [[ -n "$candidate" ]]; then
      printf '%s' "$candidate"
      return 0
    fi
  done
  return 1
}

start_mt5_stack() {
  echo "BULLIONYX: preparing MetaTrader 5 with the project MT5 manager..."

  local manager="$ROOT/scripts/mt5_bridge.py"
  local logfile="$LOG_DIR/mt5-bridge.log"
  local pidfile="$PID_DIR/mt5-bridge.pid"
  local terminal_exe="$MT5_TERMINAL_EXE"
  local server_exe="$MT5_SERVER_EXE"
  local expected_server
  local terminal_log="$LOG_DIR/mt5-terminal.log"
  touch "$terminal_log"

  if [[ ! -f "$manager" ]]; then
    echo "Project MT5 manager is missing: $manager" >&2
    return 1
  fi

  # Reuse an already running bridge instead of creating a second RPyC server.
  # Preserve the managed marker when this launcher started the bridge during
  # an earlier partially successful startup; otherwise stop/Ctrl+C would
  # incorrectly treat its own bridge as externally owned.
  if port_open "$MT5_HOST" "$MT5_PORT"; then
    local manager_status
    manager_status="$(env WINEPREFIX="$WINEPREFIX_VALUE" MT5_LINUX_PORT="$MT5_PORT" "$PYTHON" "$manager" status 2>/dev/null || true)"
    if grep -Eq 'Manager-owned processes: [1-9]' <<<"$manager_status"; then
      printf 'managed\n' > "$pidfile"
      echo "  MT5 bridge: listening at $MT5_HOST:$MT5_PORT (project manager ownership confirmed)"
    else
      printf 'external\n' > "$pidfile"
      echo "  MT5 bridge: already listening at $MT5_HOST:$MT5_PORT (externally managed)"
    fi
    return 0
  fi

  # Backward compatibility with the old MT5_TERMINAL_PATH variable.
  # Never treat the MetaTrader installer as the installed terminal executable.
  if [[ -z "$terminal_exe" && -n "$MT5_TERMINAL_PATH" ]]; then
    case "$(basename "$MT5_TERMINAL_PATH" | tr '[:upper:]' '[:lower:]')" in
      mt5setup.exe|webview2.exe)
        echo "  Ignoring MT5_TERMINAL_PATH=$MT5_TERMINAL_PATH (installer, not terminal)."
        ;;
      terminal64.exe|terminal.exe)
        terminal_exe="$MT5_TERMINAL_PATH"
        ;;
      *)
        echo "  Ignoring MT5_TERMINAL_PATH because it is not named terminal64.exe or terminal.exe."
        ;;
    esac
  fi

  # Prefer the configured/known local bridge server; install the pinned
  # upstream server once when it is not present in the selected Wine prefix.
  if [[ -n "$server_exe" && ! -f "$server_exe" ]]; then
    echo "  Configured MT5_SERVER_EXE does not exist; searching known project locations."
    server_exe=""
  fi
  if [[ -z "$server_exe" ]]; then
    server_exe="$(find_mt5_server || true)"
  fi
  expected_server="${server_exe:-$WINEPREFIX_VALUE/drive_c/mt5server.exe}"

  local -a bridge_env=(
    "WINEPREFIX=$WINEPREFIX_VALUE"
    "MT5_LINUX_PORT=$MT5_PORT"
    "MT5_TERMINAL_LOG=$terminal_log"
  )
  [[ -n "$terminal_exe" ]] && bridge_env+=("MT5_TERMINAL_EXE=$terminal_exe")
  [[ -n "$server_exe" ]] && bridge_env+=("MT5_SERVER_EXE=$server_exe")
  [[ -n "$WINE_BIN_CFG" ]] && bridge_env+=("WINE_BIN=$WINE_BIN_CFG")

  if [[ ! -f "$expected_server" ]]; then
    echo "  MT5 bridge server not installed; installing the pinned project dependency..."
    if ! env "${bridge_env[@]}" "$PYTHON" "$manager" install >>"$logfile" 2>&1; then
      echo "MT5 bridge installation failed. Recent log:" >&2
      tail -n 60 "$logfile" >&2 || true
      return 1
    fi
  fi

  # Mark manager ownership before creating processes so an interrupted or
  # partially failed manager start is still cleaned by the supervisor EXIT trap.
  printf 'managed\n' > "$pidfile"
  echo "  MT5 terminal + RPyC bridge: starting via scripts/mt5_bridge.py..."
  if ! env "${bridge_env[@]}" "$PYTHON" "$manager" start >>"$logfile" 2>&1; then
    echo "MT5 terminal/bridge startup failed. Recent log:" >&2
    tail -n 60 "$logfile" >&2 || true
    return 1
  fi

  if ! wait_for_port "$MT5_HOST" "$MT5_PORT" 35; then
    echo "MT5 bridge did not open $MT5_HOST:$MT5_PORT." >&2
    tail -n 60 "$logfile" >&2 || true
    return 1
  fi

  # The Python manager owns the detached Wine bridge process and its PID file.
  # Mark it so launch.sh stop can call the manager's orderly stop command.
  printf 'managed\n' > "$pidfile"
  echo "  MT5 terminal: started/reused in $WINEPREFIX_VALUE"
  echo "  MT5 bridge: listening at $MT5_HOST:$MT5_PORT"
  echo "  MT5 terminal diagnostics: $terminal_log"
}

start_stack() {
  local start_rag="$1" start_mcp="$2"
  local mt5_readiness_degraded=false
  mkdir -p "$PID_DIR" "$LOG_DIR"
  exec 9>"$RUNTIME/launcher.lock"
  if ! flock -n 9; then
    echo "Another launch.sh start/stop operation is already running." >&2
    return 1
  fi

  # Refuse to start beside an old standalone five-hour process. The new
  # architecture has one dashboard-owned runner and no separate trader PID.
  if pid_alive "$PID_DIR/trader.pid"; then
    echo "A legacy standalone trader is still running (PID $(cat "$PID_DIR/trader.pid"))." >&2
    echo "Stop that process cleanly before starting the dashboard-managed engine." >&2
    return 1
  fi
  rm -f "$PID_DIR/trader.pid"

  echo
  echo "BULLIONYX — starting the XAUUSD autonomous trading platform"
  echo "  Autonomous execution: OFF until explicitly started in the dashboard"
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

  if ! http_ready "http://$DASHBOARD_CHECK_HOST:$DASHBOARD_PORT/health" 45; then
    echo "Trading dashboard health endpoint is not ready." >&2
    return 1
  fi

  local expected_server
  expected_server="$(cfg MT5_SERVER)"
  if [[ -z "$expected_server" ]]; then
    echo "MT5_SERVER is empty; refusing to declare the terminal linked to a known demo account." >&2
    return 1
  fi
  echo "BULLIONYX: verifying terminal login, demo server identity and live XAUUSD feed..."
  if ! wait_mt5_session "http://$DASHBOARD_CHECK_HOST:$DASHBOARD_PORT/api/v1/connection" "$expected_server" 45; then
    mt5_readiness_degraded=true
    echo
    echo "BULLIONYX WARNING: MT5 market-data readiness is DEGRADED."
    echo "  The dashboard, MT5 terminal and bridge will remain running."
    echo "  Autonomous execution remains blocked until the expected demo account"
    echo "  and fresh XAUUSD quote/candles are verified by the dashboard."
    echo "  Do not bypass quote-freshness or execution safety checks."
    echo
  fi

  echo
  if [[ "$mt5_readiness_degraded" == true ]]; then
    echo "BULLIONYX platform services are running in DEGRADED mode."
  else
    echo "BULLIONYX platform and MT5 market-data session are ready."
  fi
  echo "  Trading dashboard: http://$DASHBOARD_HOST:$DASHBOARD_PORT/"
  echo "  AI Trader chat:    http://$DASHBOARD_HOST:$DASHBOARD_PORT/ai"
  if truthy "$start_rag"; then echo "  Research API:      http://$RAG_HOST:$RAG_PORT/docs"; fi
  if truthy "$start_mcp" && [[ -n "$MCP_USER" && -n "$MCP_PASSWORD" ]]; then
    echo "  MCP endpoint:      http://$MCP_HOST:$MCP_PORT/mcp"
  fi
  echo
  if [[ "$mt5_readiness_degraded" == true ]]; then
    echo "  NEXT: Open the dashboard and inspect MT5 account/feed status."
    echo "  Start Autonomous remains disabled until fresh XAUUSD data is verified."
  else
    echo "  NEXT: Open the dashboard and press Start Autonomous when desired."
  fi
  echo "  Logs:  $LOG_DIR/"
  echo "  Stop:  ./launch.sh stop"
  echo
}

request_autonomous_stop() {
  local url="http://$DASHBOARD_CHECK_HOST:$DASHBOARD_PORT/api/v1/runner/stop"
  "$PYTHON" - "$url" <<'PY' 2>/dev/null || true
import sys, urllib.request
request = urllib.request.Request(sys.argv[1], data=b"{}", headers={"Content-Type":"application/json"}, method="POST")
try:
    with urllib.request.urlopen(request, timeout=8) as response:
        print(response.read().decode()[:500])
except Exception as exc:
    print(f"Dashboard autonomous-stop request unavailable: {exc}")
PY
}

stop_service() {
  local name="$1"
  local pidfile="$PID_DIR/$name.pid"
  [[ -f "$pidfile" ]] || return 0
  local pid
  pid="$(cat "$pidfile" 2>/dev/null || true)"
  if [[ "$pid" == "external" ]]; then
    rm -f "$pidfile"
    echo "  $name: externally managed; left running"
    return 0
  fi
  if [[ "$name" == "postgres" && "$pid" == "managed" ]]; then
    echo "  postgres: stopping Docker Compose service owned by this launcher..."
    (cd "$ROOT" && docker compose stop postgres) || true
    rm -f "$pidfile"
    return 0
  fi
  if [[ "$name" == "mt5-bridge" && "$pid" == "managed" ]]; then
    echo "  mt5-bridge: stopping through project MT5 manager..."
    env WINEPREFIX="$WINEPREFIX_VALUE" MT5_LINUX_PORT="$MT5_PORT" \
      "$PYTHON" "$ROOT/scripts/mt5_bridge.py" stop || true
    rm -f "$pidfile"
    return 0
  fi
  if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
    echo "  $name: stopping (PID $pid)"
    kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    local grace_seconds=10
    [[ "$name" == "dashboard" ]] && grace_seconds=45
    local tries=0
    while kill -0 "$pid" 2>/dev/null && (( tries < grace_seconds * 2 )); do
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
  echo "BULLIONYX: stopping dashboard-managed autonomous trading..."
  if http_ready "http://$DASHBOARD_CHECK_HOST:$DASHBOARD_PORT/health"; then
    request_autonomous_stop
    echo "  Waiting up to 45 seconds for the autonomous runner to finish its current cycle..."
    "$PYTHON" - "http://$DASHBOARD_CHECK_HOST:$DASHBOARD_PORT/api/v1/runner/status" <<'PY' || true
import json, sys, time, urllib.request
url=sys.argv[1]
deadline=time.monotonic()+45
while time.monotonic()<deadline:
    try:
        with urllib.request.urlopen(url, timeout=4) as response:
            state=json.loads(response.read().decode())
        if not state.get("running"):
            print("  Autonomous engine: stopped")
            break
    except Exception:
        break
    time.sleep(1)
else:
    print("  Runner is still stopping; inspect dashboard.log before terminating the dashboard.")
PY
  fi
  stop_service trader
  stop_service mcp
  stop_service dashboard
  stop_service rag-api
  stop_service postgres
  stop_service mt5-bridge
  echo "BULLIONYX services and manager-owned MetaTrader processes stopped."
  echo "Open positions are not force-closed; existing broker-side SL/TP remain at the broker."
}

show_status() {
  echo "BULLIONYX service status"
  local name pid host port
  for name in mt5-terminal mt5-bridge rag-api dashboard mcp; do
    if pid_alive "$PID_DIR/$name.pid"; then
      echo "  $name: running (PID $(cat "$PID_DIR/$name.pid"))"
    elif [[ -f "$PID_DIR/$name.pid" && "$(cat "$PID_DIR/$name.pid")" == "external" ]]; then
      echo "  $name: external service"
    elif [[ "$name" == "mt5-bridge" && -f "$PID_DIR/$name.pid" && "$(cat "$PID_DIR/$name.pid")" == "managed" ]]; then
      if port_open "$MT5_HOST" "$MT5_PORT"; then
        echo "  $name: running via project MT5 manager"
      else
        echo "  $name: managed but bridge port is closed"
      fi
    else
      echo "  $name: stopped"
    fi
  done
  "$PYTHON" - "http://$DASHBOARD_CHECK_HOST:$DASHBOARD_PORT/api/v1/runner/status" <<'PY' || true
import json,sys,urllib.request
try:
    with urllib.request.urlopen(sys.argv[1],timeout=3) as r:
        print("  runner:", json.dumps(json.loads(r.read().decode()), ensure_ascii=False))
except Exception as exc:
    print("  runner: unavailable ("+str(exc)+")")
PY
}

follow_logs() {
  local name="${1:-dashboard}"
  case "$name" in
    trader|dashboard) name=dashboard ;;
    rag-api|mcp|mt5-terminal|mt5-bridge) ;;
    *) echo "Unknown log service: $name" >&2; exit 2 ;;
  esac
  local file="$LOG_DIR/$name.log"
  [[ "$name" == "mt5-terminal" ]] && file="$LOG_DIR/mt5-terminal.log"
  touch "$file"
  tail -n 100 -F "$file"
}

supervisor_pid_is_valid() {
  local pid="$1" cwd command
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  cwd="$(readlink -f "/proc/$pid/cwd" 2>/dev/null || true)"
  command="$("$PYTHON" - "/proc/$pid/cmdline" <<'PY'
import pathlib, sys
print(pathlib.Path(sys.argv[1]).read_bytes().replace(bytes([0]), b" ").decode(errors="replace"))
PY
  )"
  [[ "$cwd" == "$ROOT" && "$command" == *launch.sh* ]]
}

request_supervisor_shutdown() {
  [[ -f "$SUPERVISOR_PID_FILE" ]] || return 1
  local pid
  pid="$(cat "$SUPERVISOR_PID_FILE" 2>/dev/null || true)"
  if ! supervisor_pid_is_valid "$pid"; then
    rm -f "$SUPERVISOR_PID_FILE"
    return 1
  fi
  echo "BULLIONYX: requesting foreground supervisor PID $pid to stop all owned services..."
  "$PYTHON" - "$pid" <<'PY' || return 1
import os, signal, sys
pid = int(sys.argv[1])
try:
    pgid = os.getpgid(pid)
    children = open(f"/proc/{pid}/task/{pid}/children", encoding="ascii").read().split()
    for raw in children:
        try:
            child = int(raw)
            if os.getpgid(child) != pgid:
                continue
            child_command = open(f"/proc/{child}/cmdline", "rb").read().replace(bytes([0]), b" ").decode(errors="replace")
            if "mt5_bridge.py" in child_command:
                continue
            os.kill(child, signal.SIGTERM)
        except (OSError, ProcessLookupError, ValueError):
            pass
    os.kill(pid, signal.SIGTERM)
except ProcessLookupError:
    pass
PY
  local tries=0
  while (( tries < 180 )); do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "BULLIONYX platform shutdown completed."
      return 0
    fi
    sleep 0.5
    ((tries+=1))
  done
  echo "Supervisor PID $pid is still stopping; inspect its foreground terminal logs." >&2
  return 1
}

ACTION="${1:-start}"
if (($#)); then shift; fi
USE_RAG="$START_RAG"
USE_MCP="$START_MCP"
LEGACY_HOURS_ARG=false

if [[ "$ACTION" == "logs" ]]; then
  follow_logs "${1:-trader}"
  exit 0
fi

while (($#)); do
  case "$1" in
    --hours) _ignored_hours="${2:?Missing value for --hours}"; LEGACY_HOURS_ARG=true; shift 2 ;;
    --poll-seconds) _ignored_poll="${2:?Missing value for --poll-seconds}"; shift 2 ;;
    --no-rag) USE_RAG=false; shift ;;
    --with-mcp) USE_MCP=true; shift ;;
    --no-mcp) USE_MCP=false; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# Keep the host awake for the complete foreground-supervisor lifetime. The
# helper holds a systemd-logind inhibitor while the child launcher runs; the
# lock is released automatically on normal exit, Ctrl+C, or ./launch.sh stop.
if [[ "$ACTION" == "start" && "${BULLIONYX_SLEEP_INHIBIT_ACTIVE:-false}" != "true" ]]; then
  KEEP_AWAKE="$(cfg BULLIONYX_KEEP_AWAKE)"
  KEEP_AWAKE="${KEEP_AWAKE:-true}"
  if truthy "$KEEP_AWAKE"; then
    KEEP_AWAKE_HELPER="$ROOT/scripts/keep_awake.sh"
    if [[ ! -x "$KEEP_AWAKE_HELPER" ]]; then
      echo "BULLIONYX sleep-inhibitor helper is missing or not executable: $KEEP_AWAKE_HELPER" >&2
      echo "Run: chmod +x scripts/keep_awake.sh" >&2
      exit 1
    fi
    export BULLIONYX_SLEEP_INHIBIT_ACTIVE=true
    exec "$KEEP_AWAKE_HELPER" "$ROOT/launch.sh" "${LAUNCH_ORIGINAL_ARGS[@]}"
  fi
fi

case "$ACTION" in
  start)
    if truthy "$LEGACY_HOURS_ARG"; then
      echo "NOTE: --hours is retired. Dashboard automation now runs continuously until explicitly stopped."
    fi

    # A failed/aborted earlier startup can leave project-owned detached
    # services behind after its foreground supervisor has exited. Never
    # silently reuse those services: first reject a live supervisor, then
    # clean the abandoned stack and launch a completely fresh instance.
    if [[ -f "$SUPERVISOR_PID_FILE" ]]; then
      existing_supervisor_pid="$(cat "$SUPERVISOR_PID_FILE" 2>/dev/null || true)"
      if supervisor_pid_is_valid "$existing_supervisor_pid"; then
        echo "BULLIONYX is already running under foreground supervisor PID $existing_supervisor_pid." >&2
        echo "Use ./launch.sh status or ./launch.sh stop; do not start a second supervisor." >&2
        exit 1
      fi
      rm -f "$SUPERVISOR_PID_FILE"
    fi

    echo "BULLIONYX: cleaning up any project-owned services left by an earlier launch..."
    if ! stop_stack; then
      echo "Could not acquire the launcher lock; refusing to start a second platform instance." >&2
      exit 1
    fi

    SHUTTING_DOWN=false
    LOG_FOLLOWER_PID=""
    on_shutdown() {
      local exit_code=$?
      [[ "$SHUTTING_DOWN" == true ]] && return
      SHUTTING_DOWN=true
      trap - INT TERM EXIT
      echo
      echo "BULLIONYX: foreground supervisor shutdown requested."
      if [[ -n "$LOG_FOLLOWER_PID" ]]; then
        kill -TERM "$LOG_FOLLOWER_PID" 2>/dev/null || true
        wait "$LOG_FOLLOWER_PID" 2>/dev/null || true
      fi
      stop_stack || true
      if [[ -f "$SUPERVISOR_PID_FILE" && "$(cat "$SUPERVISOR_PID_FILE" 2>/dev/null || true)" == "$$" ]]; then
        rm -f "$SUPERVISOR_PID_FILE"
      fi
      echo "BULLIONYX: foreground supervisor exited."
      exit "$exit_code"
    }
    printf '%s\n' "$$" > "$SUPERVISOR_PID_FILE"
    trap on_shutdown INT TERM EXIT
    if ! start_stack "$USE_RAG" "$USE_MCP"; then
      echo "BULLIONYX startup did not complete; cleaning up partially started services." >&2
      exit 1
    fi
    echo
    echo "BULLIONYX supervisor is active in the foreground."
    echo "Live service logs are streaming below. Press Ctrl+C or use Dashboard → Terminate Engine."
    echo "Shutdown stops the runner, dashboard, research API, MCP, MT5 bridge and manager-owned MT5 terminal."
    echo
    touch "$LOG_DIR/dashboard.log" "$LOG_DIR/rag-api.log" "$LOG_DIR/mcp.log" "$LOG_DIR/mt5-bridge.log" "$LOG_DIR/mt5-terminal.log"
    tail -n 30 -F "$LOG_DIR"/*.log &
    LOG_FOLLOWER_PID=$!
    wait "$LOG_FOLLOWER_PID"
    ;;
  stop)
    if request_supervisor_shutdown; then exit 0; fi
    stop_stack
    ;;
  restart) stop_stack; start_stack "$USE_RAG" "$USE_MCP" ;;
  status) show_status ;;
  logs) follow_logs "${1:-trader}" ;;
  -h|--help|help) usage ;;
  *) echo "Unknown action: $ACTION" >&2; usage >&2; exit 2 ;;
esac
