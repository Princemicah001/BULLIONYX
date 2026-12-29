#!/usr/bin/env bash
# Hold a logind inhibitor for the entire lifetime of the wrapped BULLIONYX process.
set -Eeuo pipefail

if (($# == 0)); then
  echo "Usage: scripts/keep_awake.sh COMMAND [ARGUMENT ...]" >&2
  exit 2
fi

if ! command -v systemd-inhibit >/dev/null 2>&1; then
  echo "BULLIONYX: systemd-inhibit is unavailable; refusing to start without the requested sleep protection." >&2
  echo "Install the systemd package or set BULLIONYX_KEEP_AWAKE=false to opt out explicitly." >&2
  exit 127
fi

echo "BULLIONYX: acquiring a system sleep/idle/lid-switch inhibitor..."
exec systemd-inhibit \
  --what=sleep:idle:handle-lid-switch:handle-suspend-key:handle-hibernate-key \
  --mode=block \
  --who=BULLIONYX \
  --why="BULLIONYX is supervising MT5 and the XAUUSD trading platform" \
  -- "$@"
