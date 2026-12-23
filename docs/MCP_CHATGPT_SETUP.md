# BULLIONYX ChatGPT ↔ MT5 MCP Server

The MCP server runs inside this repository and imports the existing GIE trading
modules. It does not reimplement broker connectivity, strategy, risk or orders.

## Data path

ChatGPT → private BULLIONYX Trading Connector → Streamable HTTP /mcp
→ gie.mcp_server → gie.trading.dashboard shared broker/runtime
→ MT5Broker → local Wine/RPyC bridge → MetaTrader 5.

The MCP service is deliberately separate from the GIE REST API/dashboard.
Do not tunnel port 8000. Only expose the dedicated MCP listener on port 8765.

## Install

From the project root:

~~~bash
source .venv/bin/activate
pip install -r requirements.txt
~~~

Add the following to the local, untracked .env file. Set the API key to the
same value configured as the private plugin's Authorization header.

~~~dotenv
BULLIONYX_MCP_API_KEY=REPLACE_WITH_PRIVATE_PLUGIN_TOKEN
BULLIONYX_MCP_ALLOWED_HOSTS=127.0.0.1:*,localhost:*,gunpowdery-yousef-intensely.ngrok-free.dev,gunpowdery-yousef-intensely.ngrok-free.dev:*
BULLIONYX_ENABLE_DEMO_TRADING=false
BROKER_TYPE=mt5_demo
ALLOW_LIVE_TRADING=false
REQUIRE_HUMAN_APPROVAL=true
~~~

BULLIONYX_ENABLE_DEMO_TRADING=false keeps order/position write tools disabled.
Set it to true only when you are ready to use explicitly confirmed demo actions.
The connector itself independently requires BROKER_TYPE=mt5_demo, the broker's
demo-only verification, ALLOW_LIVE_TRADING=false, and
REQUIRE_HUMAN_APPROVAL=true.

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

/healthz is a minimal liveness check. /mcp must reject requests without the
plugin's bearer token. The ChatGPT connector sends that token automatically.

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

- MCP requests require Authorization: Bearer ...
- The MCP listener binds to loopback only; ngrok is the only intended ingress.
- The general FastAPI dashboard and RAG API are not mounted on this service.
- Live accounts and mock broker mode are blocked by the MCP trading tools.
- Keep .env out of Git. Never paste the bearer token into public repositories
  or ordinary chat messages.
