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
MT5_LOGIN=
MT5_PASSWORD=
MT5_SERVER=
REQUIRE_HUMAN_APPROVAL=true
ALLOW_LIVE_TRADING=false
~~~

If MT5 is already logged into Exness, login fields may remain blank. Otherwise set the exact demo server name shown in the terminal; do not guess it.

## 5. Verify live data — no order placement

~~~bash
python scripts/mt5_diagnostics.py
~~~

A successful result shows connected status, mt5_demo, verified demo mode, resolved broker symbol, current bid/ask, instrument specification and M1 candle count. It also reads account telemetry, positions and pending orders. It does not test execution.

## 6. Start dashboard locally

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

This is a connectivity and telemetry milestone. It does not establish strategy profitability, slippage quality or safe live execution. Keep the automated runner stopped while validating market data. Any subsequent execution tests should be performed only on demo with human approval, hard risk limits and emergency shutdown.
