# BULLIONYX — MT5 on Linux/Wine

Connects the existing BULLIONYX broker adapter to MetaTrader 5 running inside the Wine prefix. The bridge is local to the machine; the research/RAG stack remains unchanged.

## Safety defaults

- Keep BROKER_TYPE=mock until the demo connection is verified.
- Use BROKER_TYPE=mt5_demo for the Exness demo account. The adapter fails closed unless MT5 positively reports DEMO account mode.
- Keep REQUIRE_HUMAN_APPROVAL=true and ALLOW_LIVE_TRADING=false.
- The diagnostic is read-only. It does not place, modify or close orders.
- Bind the dashboard to 127.0.0.1, not 0.0.0.0. Trading endpoints must not be exposed publicly without authentication and network controls.

## 1. Confirm MetaTrader 5 is installed

Default Wine prefix: ~/.mt5

Expected terminal:
    ~/.mt5/drive_c/Program Files/MetaTrader 5/terminal64.exe

Start MT5 and log in to the Exness demo account. Confirm it is connected and XAUUSD is visible in Market Watch. Set MT5_TERMINAL_EXE if installed elsewhere.

## 2. Install the bridge

~~~bash
cd ~/BULLIONYX
source .venv/bin/activate
python scripts/mt5_bridge.py install
~~~

This installs the optional Linux-side mt5linux client and downloads mt5server.exe from the upstream `server-1.0.0` release. The upstream 1.1.5 release contains the Linux client binary, not mt5server.exe, so the server executable is fetched from its separately tagged release. It does not reinstall Wine or MetaTrader 5.

## 3. Start the terminal bridge

~~~bash
python scripts/mt5_bridge.py start
python scripts/mt5_bridge.py status
~~~

The script starts MT5 if needed, then starts the bridge on 127.0.0.1:18812. Logs and PID are stored under ~/.local/state/bullionyx/. Stopping the bridge leaves the MT5 terminal running.

~~~bash
python scripts/mt5_bridge.py stop
~~~

Override defaults with WINEPREFIX, MT5_TERMINAL_EXE, MT5_SERVER_EXE, WINE_BIN or MT5_LINUX_PORT.

## 4. Configure BULLIONYX

Add to the local .env file. Never commit broker credentials:

~~~dotenv
BROKER_TYPE=mt5_demo
MT5_SYMBOL=XAUUSD
MT5_LINUX_HOST=127.0.0.1
MT5_LINUX_PORT=18812
# Exness MT4/MT5 server time is GMT+0; use 0.0 for Exness.
# Do not copy the +2h observed on the unrelated MetaQuotes-Demo account.
MT5_SERVER_UTC_OFFSET_HOURS=0.0
MT5_LOGIN=
MT5_PASSWORD=
MT5_SERVER=
REQUIRE_HUMAN_APPROVAL=true
ALLOW_LIVE_TRADING=false
~~~

The MCP connector now requires MT5_SERVER to be explicitly set to the exact configured MT5 demo server name, even when MT5 is already logged in. The connector compares the account server returned by MT5 against this value and blocks broker data/trading tools if they differ. MT5_LOGIN and MT5_PASSWORD may remain blank only when the terminal is already logged into that same configured Exness demo account.

### Connection supervision and data freshness

The production broker created by BULLIONYX runs its MT5 client in a separate,
supervised process (MT5_PROCESS_ISOLATION=true). The MCP/dashboard process
communicates with that agent over a private local multiprocessing pipe; the
existing Wine/RPyC bridge remains bound to loopback. This prevents a blocked
native MT5/RPyC call from occupying the MCP process's broker thread.

Defaults are:

- MT5_CONNECT_TIMEOUT_SECONDS=30: maximum time allowed for MT5 agent startup.
- MT5_INITIALIZE_TIMEOUT_MS=20000: MetaTrader's native IPC initialization deadline.
- MT5_REQUEST_TIMEOUT_SECONDS=10: maximum normal RPyC/MT5 request duration.
- MT5_HEARTBEAT_TIMEOUT_SECONDS=5: deadline for a terminal/account heartbeat.
- MT5_PROCESS_ISOLATION=true: keep the broker client in a killable child process.

A timed-out or unresponsive agent is terminated. The next broker access creates
a fresh agent and performs demo-account verification again. The MT5 terminal
itself is not automatically logged out or restarted. The native initialize() call is separately capped at 20 seconds so the connector does not wait through MetaTrader's longer default IPC timeout.

connector_status now requires a real terminal/account heartbeat, a verified
DEMO account, a valid fresh bid/ask and a usable fresh M1 candle response before
it reports connected. Quote age is checked against MAX_TICK_AGE_SECONDS.
Candle timestamps, chronological ordering, positive OHLC values and OHLC
high/low consistency are checked; the newest candle may be no older than its
timeframe plus the configured tick-age tolerance. Missing, malformed,
future-dated or stale broker data fails closed.

A timeout during an order submission can leave its broker-side outcome
uncertain if the terminal accepted the order but the response was lost. Do not
blindly repeat such an action: reconcile MT5 open positions and deal history
first. The execution journal's per-proposal attempt guard remains in force.

The attached dry-run report connected to MetaQuotes-Demo. That confirms a demo account, but it is not an Exness account. To validate Exness specifically, log into the configured MT5 demo server in the MT5 terminal and set MT5_SERVER to the exact server name displayed by that account.

### MT5 timestamp normalization

MT5 servers may expose tick and bar timestamps in broker-server time. BULLIONYX does not guess or silently correct this offset. The report supplied on 24 December showed a timestamp roughly two hours ahead while connected to MetaQuotes-Demo. That is evidence about that MetaQuotes-Demo feed only; it is not the configured server.

Exness documents GMT+0 as the MetaTrader server timezone. Therefore use MT5_SERVER_UTC_OFFSET_HOURS=0.0 for an Exness MT4/MT5 account. Do not set +2.0 merely to make the MetaQuotes-Demo quote appear current. Once the exact configured MT5 demo server is connected, verify that its tick timestamps align with UTC before enabling any analysis or execution. The adapter subtracts the configured offset from quotes, candles, positions, pending-order timestamps and deal timestamps before exposing them as UTC.

This is a server-specific setting, not a universal MetaTrader value. Change it only after independently verifying the exact server's clock. Never compensate for an incorrectly configured Linux system clock with this setting.

## 5. Verify live data — no order placement

~~~bash
python scripts/mt5_diagnostics.py
~~~

A successful result shows connected status, mt5_demo, verified demo mode, resolved broker symbol, current bid/ask, instrument specification and M1 candle count. It also reads account telemetry, positions and pending orders. It does not test execution.

## 6. Run the strategy + risk dry run (read-only)

This runs one analysis cycle using live MT5 demo quotes and broker candles. It validates candle freshness/structure, evaluates SETUP and SCALP strategies, recalculates risk against the account, and writes a JSON report. It does not create a proposal in the trading journal and never calls broker order, close, modify or cancel methods.

~~~bash
python -m gie trade-dry-run --symbol XAUUSD --mode both
~~~

Modes:
- `--mode setup`: M15 entries with configured H1/H4 trend context.
- `--mode scalp`: M5 entries with configured M15 trend context.
- `--mode both`: evaluate both strategies independently.

Report:
`data/reports/mt5_dry_run.json`

A candidate marked `ready_for_human_review` means only that the deterministic checks passed at the time of the snapshot. It is not an approval and is not an instruction to trade. Review the account server, spread, quote age, candle quality, stop distance, lot size, risk amount, reward/risk ratio and all warnings. If broker candles are absent or stale, the corresponding strategy is blocked rather than silently falling back to historical database candles.

The command refuses to run unless `BROKER_TYPE=mt5_demo`, and the MT5 adapter separately refuses any account not positively identified by MT5 as a demo account. The report contains only the final four account-login digits.

The older continuous runner can also be started in read-only mode with `gie trade-run --dry-run --mode setup --max-cycles 1`. In that mode, it skips position monitoring/management and does not persist generated proposals. Do not use `trade-run` without `--dry-run` during this validation stage.

## 7. Start dashboard locally

~~~bash
uvicorn gie.api:app --host 127.0.0.1 --port 8000
~~~

Open http://127.0.0.1:8000/dashboard

Read-only connection status:
http://127.0.0.1:8000/dashboard/api/v1/connection

Existing market endpoints:
- /dashboard/api/v1/price
- /dashboard/api/v1/candles
- /dashboard/api/v1/account
- /dashboard/api/v1/positions

## Troubleshooting

**Bridge TCP port closed**
- Run python scripts/mt5_bridge.py status.
- Inspect ~/.local/state/bullionyx/mt5server.log.
- Confirm mt5server.exe exists in the selected Wine prefix and local port 18812 is not blocked.

**No account returned**
- Log into the Exness demo account in MT5 GUI.
- Confirm the exact server and connected account are visible.
- Do not place passwords in command history or source control.

**XAUUSD not found**
- Add XAUUSD to Market Watch. The broker adapter searches common gold symbol suffixes.

**Safety block**
- Demo mode refuses to continue if account mode is absent or not DEMO. Verify the MT5 GUI is logged into a demo account. Do not weaken this check.

## Current boundary

The read-only analysis milestone now exercises broker candles, deterministic strategy signals and a second risk validation. MT5 server-clock timestamps are normalized using the MT5_SERVER_UTC_OFFSET_HOURS setting. It still does not establish strategy profitability, realistic fills, slippage quality or safe live execution. Keep order execution disabled while evaluating reports. Any later execution tests must remain on a verified demo account with human approval, hard risk limits and the emergency shutdown available.


## Autonomous MT5 demo mode

BULLIONYX can run its scalp/setup runner unattended on a verified MT5 demo
account. This is a separate opt-in from enabling demo order writes:

```env
BROKER_TYPE=mt5_demo
MT5_SERVER=<exact server displayed by the selected MT5 demo account>
ALLOW_LIVE_TRADING=false
REQUIRE_HUMAN_APPROVAL=true
BULLIONYX_ENABLE_DEMO_TRADING=true
BULLIONYX_ENABLE_AUTONOMOUS_DEMO=true
```

Restart the MCP service after changing the environment. Verify
`connector_status` reports `account_server_verified=true`,
`market_data_verified=true`, `execution_safety_verified=true` and
`autonomous_trading_ready=true`. Start the runner through the authenticated
MCP tool only after that preflight succeeds. The runner scans only the
`MT5_SYMBOLS` allowlist and manages positions recorded by its own journal;
it does not close unrelated/manual positions. It retains all deterministic
risk limits and the emergency kill switch. Live trading remains unsupported.
