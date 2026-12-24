# BULLIONYX ChatGPT ↔ MT5 MCP Server

The MCP server runs inside this repository and imports the existing GIE trading
modules. It does not reimplement broker connectivity, strategy, risk or orders.

## Data path

ChatGPT → private BULLIONYX Trading Connector → Streamable HTTP /mcp
→ gie.mcp_server → gie.trading.dashboard shared broker/runtime
→ supervised MT5 agent process → MT5Broker → local Wine/RPyC bridge → MetaTrader 5.

The MCP service is deliberately separate from the GIE REST API/dashboard.
The MT5 client is process-isolated by default. A blocked MT5/RPyC operation is bounded by the agent request deadline; an unresponsive agent is terminated and recreated on the next connection attempt. connector_status only reports connected after a live terminal/account heartbeat, verified demo mode, a fresh bid/ask and fresh M1 candles.
Do not tunnel port 8000. Only expose the dedicated MCP listener on port 8765.

## Install

From the project root:

~~~bash
source .venv/bin/activate
pip install -r requirements.txt
~~~

Add these values to the local, untracked .env file. Use a long unique password
for the browser authorization page; do not reuse your Exness password.

~~~dotenv
BULLIONYX_MCP_PUBLIC_URL=https://YOUR-PUBLIC-HOST
BULLIONYX_MCP_ALLOWED_HOSTS=127.0.0.1:*,localhost:*,YOUR-PUBLIC-HOST,YOUR-PUBLIC-HOST:*
BULLIONYX_OAUTH_USERNAME=admin
BULLIONYX_OAUTH_PASSWORD=REPLACE_WITH_A_LONG_RANDOM_PASSWORD
BULLIONYX_OAUTH_DB_PATH=./data/bullionyx_oauth.sqlite3
BULLIONYX_ENABLE_DEMO_TRADING=false
BROKER_TYPE=mt5_demo
ALLOW_LIVE_TRADING=false
REQUIRE_HUMAN_APPROVAL=true
~~~

The OAuth issuer defaults to BULLIONYX_MCP_PUBLIC_URL and the protected resource
defaults to BULLIONYX_MCP_PUBLIC_URL/mcp. Keep demo trading disabled while
testing the connection. The OAuth password is only for authorizing ChatGPT;
it is not your MT5 or Exness password.

## Run

Keep the database and MT5 Wine bridge running. In one terminal:

~~~bash
python scripts/mt5_bridge.py status
~~~

In another terminal, start the dedicated MCP process:

~~~bash
uvicorn gie.mcp_server:app --host 127.0.0.1 --port 8765
~~~

In a third terminal, point the existing ngrok hostname at port 8765:

~~~bash
ngrok http 8765
~~~

If your ngrok account has a reserved domain, configure that reserved hostname
for this tunnel so it matches the private plugin URL. Do not tunnel port 8000.

## Verify locally

~~~bash
curl -s http://127.0.0.1:8765/healthz
curl -i http://127.0.0.1:8765/mcp
~~~

/healthz is a minimal public liveness check. /mcp must reject requests without
an OAuth bearer token. The MCP OAuth metadata and dynamic client registration
endpoints are served by the SDK; the browser login is /login.

## Exposed tools

Read:
- connector_status
- get_account
- get_market_snapshot
- get_candles
- get_positions
- get_pending_orders
- get_trade_history
- get_recent_trade_records
- list_trade_proposals

Strategy:
- generate_trade_proposal runs the existing BULLIONYX strategy and preliminary
  risk checks. It never places an order.

Controlled demo writes:
- approve_trade_proposal records separate explicit user approval.
- execute_approved_trade requires a second explicit confirmation and routes
  only through ExecutionEngine.execute_proposal, which reruns live risk checks.
- modify_demo_position can add/tighten a stop but cannot remove or loosen it.
- close_demo_position closes a specified demo position.
- cancel_demo_pending_order cancels a specified pending demo order.
- set_trading_kill_switch changes the BULLIONYX emergency stop.

Execution attempts are persisted per proposal ID. An attempted proposal cannot
be re-submitted through the MCP tool; inspect broker positions and history before
any manual recovery. No autonomous runner is started by this MCP server.

## Security

- MCP requests require an OAuth Bearer access token issued by the integrated provider.
- OAuth authorization codes use PKCE; access tokens expire and refresh tokens rotate.
- OAuth client registration, authorization metadata, protected-resource metadata and revocation are served by the MCP SDK.
- The browser login password is independent of MT5 credentials. Store the OAuth SQLite database persistently and keep it out of Git.
- The MCP listener binds to loopback only; ngrok is the only intended ingress.
- The general FastAPI dashboard and RAG API are not mounted on this service.
- Live accounts and mock broker mode are blocked by the MCP trading tools.
- Keep .env out of Git. Never paste the bearer token into public repositories
  or ordinary chat messages.
