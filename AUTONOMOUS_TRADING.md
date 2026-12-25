# BULLIONYX — Persistent Autonomous XAUUSD Trading

BULLIONYX is operated as a persistent, dashboard-managed autonomous trading system. There is no five-hour runtime limit. The engine remains active until the account owner pauses or stops it, a hard safety gate halts it, or the dashboard service itself is stopped.

## 1. Operating model

The local platform and the trading engine have separate lifecycles:

- `./launch.sh` starts PostgreSQL, MT5/Wine and its RPyC bridge, the research API, the dashboard and optional MCP.
- Trading remains OFF after platform startup.
- The account owner opens the dashboard and explicitly selects **Start AutoTrading**.
- The dashboard performs its broker, account, market-data and Groq checks, then starts one persistent background runner inside the dashboard service.
- The runner continues across browser refreshes, closed browser tabs and visits to the AI Trader chat. It does not depend on the browser remaining open.
- The engine stops when the account owner selects **Stop Automation**, activates the emergency stop, or stops the dashboard service.

The dashboard service owns the runner process. A machine reboot, process crash or dashboard service restart stops the in-process runner; it does not silently resume trading. After service recovery, inspect MT5 and the dashboard, then start automation again. The trading dashboard and AI Trader console share four responsive appearance modes—Dark, Light, Evening and Morning—and remember the selected theme in the browser.

## 2. Required private `.env` settings

Keep `.env` private and do not commit credentials. Configure the exact demo server name shown in the open MT5 terminal.

```dotenv
BROKER_TYPE=mt5_demo
MT5_SERVER=MetaQuotes-Demo
MT5_SYMBOL=XAUUSD
MT5_SYMBOLS=["XAUUSD"]

ALLOW_LIVE_TRADING=false
REQUIRE_HUMAN_APPROVAL=false
EMERGENCY_SHUTDOWN=false

BULLIONYX_ENABLE_DEMO_TRADING=true
BULLIONYX_ENABLE_AUTONOMOUS_DEMO=true
AI_TRADER_ENABLED=true

LLM_PROVIDER=groq
GROQ_API_KEY=your_single_groq_account_key
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_MODEL=openai/gpt-oss-20b
```

Use exactly one active Groq account credential for this deployment. Do not configure multiple account keys to bypass provider limits. The shared local quota ledger applies to both the autonomous engine and the dashboard chat.

The three execution settings have distinct purposes:

- `ALLOW_LIVE_TRADING=false` permanently blocks live-account execution in this demo-first build.
- `REQUIRE_HUMAN_APPROVAL=false` disables per-order approval so the authorised demo runner can execute autonomously.
- `BULLIONYX_ENABLE_DEMO_TRADING=true` and `BULLIONYX_ENABLE_AUTONOMOUS_DEMO=true` are both required for autonomous MT5 demo writes.

The application also verifies the MT5 demo-only adapter, exact configured server, account permissions and terminal Algo Trading permissions before executing orders. The runner is restricted to XAUUSD.

## 3. Start the local platform

From the project directory:

```bash
cd ~/bullionyx
git pull --ff-only origin main
source .venv/bin/activate
chmod +x launch.sh
./launch.sh
```

Open:

- Trading dashboard: http://127.0.0.1:8001/
- AI Trader chat and live activity: http://127.0.0.1:8001/ai
- Research API documentation: http://127.0.0.1:8000/docs

The launcher intentionally does not start the trader. Confirm that the dashboard reports the intended MT5 demo account and a healthy connection before pressing Start AutoTrading.

## 4. Start autonomous trading from the dashboard

In the **Autonomous XAUUSD Trading** panel, press **Start AutoTrading**. Confirm the prompt.

The start request verifies:

1. The active broker is the MT5 demo-only adapter and the actual server matches `MT5_SERVER`.
2. MT5 account trading permission and terminal Algo Trading/API permissions are enabled.
3. XAUUSD is tradeable and the current broker quote is fresh and within the configured spread limit.
4. M5, M15, H1 and H4 broker histories contain sufficient candles.
5. Existing positions are either absent or are already-linked BULLIONYX XAUUSD positions with a broker-side stop-loss. Unmanaged/manual positions and pending orders block startup.
6. Groq is configured and its structured analysis preflight succeeds.
7. No emergency shutdown is active and no other BULLIONYX runner holds the session lock.

After these checks, the dashboard starts the continuous runner. There is no time-based auto-stop. The model analyses the market and proposes decisions; deterministic application code validates every trade against the hard execution and risk gates before an order can be sent.

## 5. Strategy Brain and free market intelligence

The persistent runner also hosts a deterministic XAUUSD strategy radar. It scans the 25-rule catalogue using completed M5, M15, H1, H4 and D1 MT5 candles, records setup state transitions and exposes candidate counts and scanner health in runner status. Fresh triggered candidates can request an earlier AI review than the ordinary analysis timer, subject to a bounded review throttle. The radar never submits orders.

Only rules with sufficient broker OHLC inputs are active in the initial radar. DXY divergence, silver confirmation/pairs, post-CPI/NFP second-wave logic and LBMA auction anomalies remain data-dependent and are not guessed from unrelated feeds. The volatility overlay is a realized XAUUSD ATR percentile, not GVZ. See docs/XAUUSD_STRATEGY_BRAIN.md for the complete status matrix.

The autonomous information stack uses free official RSS and public datasets: Federal Reserve, BLS, BEA, ECB, BoJ and BoE RSS; BLS Public Data API; optional free-key FRED series; CFTC public COT data; and GDELT discovery metadata. Twelve Data quote polling is disabled in the autonomous runner. No paid newswire or paid economic calendar is required. See docs/FREE_MARKET_INTELLIGENCE_SOURCES.md for endpoints, limitations, cadence and source licensing notes.

Free government release sources do not provide a complete consensus forecast calendar or point-in-time release revisions. News headlines are not order triggers. When scheduled-event actual/consensus data is unavailable, post-news strategies remain disabled rather than inventing the missing inputs.

## 6. Risk and execution constraints

The autonomous dashboard runner applies these maximum caps even if the general configuration is more permissive:

| Control | Maximum |
|---|---:|
| Risk per trade | 0.25% of equity |
| Daily loss | 1.00% |
| Peak-to-trough drawdown | 2.00% |
| Concurrent XAUUSD positions | 1 |
| Total exposure | 10.00% |
| Stop-loss | Mandatory |

The configured spread, slippage, minimum reward/risk, quote freshness, broker permissions and emergency-stop gates also remain active. These controls are hard limits; AI chat instructions cannot override them.

## 7. Dashboard controls

**Start AutoTrading** — Runs the persistent autonomous engine after preflight. It evaluates XAUUSD, opens eligible positions and manages positions recorded as BULLIONYX-owned.

**Pause Entries** — Stops new entries while the runner continues to monitor existing positions, reconcile trades and apply eligible position-management logic.

**Resume Entries** — Restarts new-entry scanning in an active session, provided the emergency stop is clear and all risk gates pass.

**Stop Automation** — Stops the runner after its current cycle. It does not submit forced market closes. Existing positions remain open at MT5 with their current broker-side SL/TP. AI thesis reviews and trailing management pause until automation is started again. Inspect open positions directly in MT5 before leaving them unattended.

**Emergency Stop** — Immediately halts autonomous activity and blocks new entries. It does not submit forced close orders. Inspect all open MT5 positions and their broker-side protection directly.

A stop-loss is not a guarantee against gaps, execution slippage, broker outages or other market risks. Keep the terminal, bridge, network and computer running while the engine is active.

## 8. Stop the platform

Use **Stop Automation** in the dashboard to stop only the engine while leaving the platform open.

To stop the complete local platform:

```bash
./launch.sh stop
```

The launcher asks the dashboard-owned runner to stop, waits for its current cycle to finish, then stops local services and the MT5 bridge manager. The MetaTrader desktop terminal is left open. Open positions are not force-closed; existing broker-side SL/TP remain at the broker.

## 9. Status and logs

```bash
./launch.sh status
./launch.sh logs dashboard
./launch.sh logs rag-api
./launch.sh logs mt5-bridge
```

The dashboard exposes the runner state at `/api/v1/runner/status` and activity at `/api/v1/ai/activity`. The AI Trader chat can explain the current market thesis, analysis decisions, active positions, risk state, entry pauses and execution outcomes.

## 10. Interpreting results

A profitable five-hour demo run is useful evidence that the software and broker path operated during that test window. It does not establish a stable long-term edge or guarantee future returns. Track realised P/L separately from floating equity, include spread, swaps, commissions and slippage, and evaluate performance across changing market regimes before considering any change in account type or risk limits.
