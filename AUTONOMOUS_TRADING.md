# BULLIONYX — Persistent Autonomous XAUUSD Trading

BULLIONYX is operated as a persistent, dashboard-managed autonomous trading system. There is no five-hour runtime limit. The engine remains active until the account owner pauses or stops it, a hard safety gate halts it, or the dashboard service itself is stopped.

## 1. Operating model

The local platform and the trading engine have separate lifecycles:

- `./launch.sh` starts PostgreSQL, MT5/Wine and its RPyC bridge, the research API, the dashboard and optional MCP.
- Trading remains OFF after platform startup.
- The account owner opens the dashboard and explicitly selects **Start AutoTrading**.
- The dashboard verifies the broker, demo account, market data and deterministic risk gates, then starts one persistent background runner inside the dashboard service. Groq is not required for entries in the deterministic Strategy Brain profile; it remains a separate dependency for AI chat and other LLM-assisted features.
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
python -m compileall -q gie scripts tests
pytest -q
chmod +x launch.sh
./launch.sh
```

**Keep this terminal open.** The launcher runs as the foreground supervisor and streams the dashboard, research API, MCP, MT5 bridge and MT5 terminal logs into this terminal. It does not exit into a detached one-second loop. Use a second terminal for independent commands.

The launcher also acquires a `systemd-inhibit` lock by default through `scripts/keep_awake.sh`. While the foreground supervisor is alive, it blocks system sleep, idle suspend, and lid/suspend/hibernate-key sleep handling. The lock is released automatically when the launcher exits, including orderly `./launch.sh stop` and Ctrl+C cleanup. The display may still turn off; the machine remains awake so MT5 and the dashboard can continue processing. Connect the laptop to power: preventing suspend increases battery consumption. This cannot protect against battery depletion, power loss, overheating, a kernel crash, manual shutdown, or network failure.

`BULLIONYX_KEEP_AWAKE=true` is the default. Set `BULLIONYX_KEEP_AWAKE=false` in `.env` only to opt out. If `systemd-inhibit` is unavailable, normal startup fails closed rather than silently running without the requested protection.

Startup does not declare the platform ready merely because the RPyC port is open. It waits for the dashboard connection check to confirm the logged-in account, exact `MT5_SERVER` identity, MT5 terminal connection and fresh XAUUSD market data. It prints an explicit **MT5 LOGIN CONFIRMED** line before announcing readiness. If the terminal needs a manual login, complete it in the MT5 window while the supervisor is waiting. If synchronization times out, the launcher fails closed and cleans up its manager-owned processes.

Open:

- Trading dashboard: http://127.0.0.1:8001/
- AI Trader chat and live activity: http://127.0.0.1:8001/ai
- Research API documentation: http://127.0.0.1:8000/docs

The launcher does not start trading automatically. After startup, confirm the dashboard shows the intended MT5 demo login and XAUUSD feed. Then explicitly select **Start AutoTrading**.

## 4. Start autonomous trading from the dashboard

In the **Autonomous XAUUSD Trading** panel, press **Start AutoTrading**. Confirm the prompt.

The start request verifies:

1. The active broker is the MT5 demo-only adapter and the actual server matches `MT5_SERVER`.
2. MT5 account trading permission and terminal Algo Trading/API permissions are enabled.
3. XAUUSD is tradeable and the current broker quote is fresh and within the configured spread limit.
4. M5, M15, H1 and H4 broker histories contain sufficient candles.
5. Existing positions are either absent or are already-linked BULLIONYX XAUUSD positions with a broker-side stop-loss. Unmanaged/manual positions and pending orders block startup.
6. The deterministic Strategy Brain profile is enabled for MT5 demo. Groq credentials are not required for this entry path; AI chat and other LLM-assisted functions may be unavailable during provider cooldowns.
7. No emergency shutdown is active and no other BULLIONYX runner holds the session lock.

After these checks, the dashboard starts the continuous runner. There is no time-based auto-stop. The Strategy Brain evaluates completed XAUUSD candles, and the deterministic proposal builder prepares fresh triggers for execution. Every proposal still passes the independent broker and risk gates before an order can be sent.

## 5. Strategy Brain and free market intelligence

The persistent runner hosts a deterministic XAUUSD Strategy Brain. It polls M5, M15, H1, H4 and D1 broker candles on an independent one-second target loop, records setup state transitions and exposes per-strategy readiness, data gaps, scan duration and actual scan interval in runner status. The current catalog contains 26 base rules and 33 candle-family/timeframe rules (59 total, 51 active). Fresh TRIGGERED candidates in the autonomous MT5 demo profile are converted directly into deterministic proposals without requiring a Groq call. Reference targets are preserved where nearer and capped by timeframe at 1.5R (M5), 1.75R (M15), 2.0R (H1) and 2.5R (H4) by default. Strategy-managed positions also have a near-target reversal profit-capture rule and maximum holding horizons of 90 minutes (M5), 4 hours (M15), 12 hours (H1) and 36 hours (H4). These exits require fresh broker quotes; stale-feed periods leave broker-side SL/TP in place. All proposals still pass through ExecutionEngine and RiskEngine; the radar cannot bypass demo-only, account, spread, slippage, margin, stop-loss or emergency-stop checks.

The current rule states distinguish TRIGGERED, ARMED, NO_SETUP, BLOCKED_SPREAD, DATA_UNAVAILABLE, RESEARCH_ONLY, DATA_DEPENDENT and CONTEXT_ONLY. Each active rule has its own minimum candle-history requirements. D1 history and D1 signal expiry allow a five-calendar-day grace period for normal weekend and holiday closures; intraday history retains stricter freshness checks. The latest 1,500 changed per-strategy evaluations are retained with source bars, timestamps and reasons in the trading journal. DXY divergence, silver confirmation/pairs, post-CPI/NFP second-wave logic and LBMA auction anomalies remain unavailable until their required external inputs are validated. The volatility overlay is a realized XAUUSD ATR percentile, not GVZ. See docs/XAUUSD_STRATEGY_BRAIN.md for the complete status matrix.

A stale MT5 quote is treated separately from an account heartbeat. The isolated broker retries after rebuilding its client, can restart the manager-owned local RPyC service, and only restarts the manager-owned terminal/bridge stack when MT5 reports `terminal_info.connected=false`. Recovery uses bounded backoff and never acts on stale prices. If the terminal or broker network is genuinely unavailable, new entries and quote-based profit capture remain paused; broker-side SL/TP remain the protection until a fresh quote returns.

The autonomous information stack uses free official RSS and public datasets: Federal Reserve, BLS, BEA, ECB, BoJ and BoE RSS; BLS Public Data API; optional free-key FRED series; CFTC public COT data; and GDELT discovery metadata. Twelve Data quote polling is disabled in the autonomous runner. No paid newswire or paid economic calendar is required. See docs/FREE_MARKET_INTELLIGENCE_SOURCES.md for endpoints, limitations, cadence and source licensing notes.

Free government release sources do not provide a complete consensus forecast calendar or point-in-time release revisions. News headlines are not order triggers. When scheduled-event actual/consensus data is unavailable, post-news strategies remain disabled rather than inventing the missing inputs.

## 6. Risk and execution constraints

The current autonomous MT5 demo profile applies these values:

| Control | Configured value |
|---|---:|
| Risk per trade | 3.00% of current MT5 balance |
| Daily loss cutoff | Disabled in this demo profile |
| Peak-equity drawdown pause | Disabled in this demo profile |
| Concurrent XAUUSD position-count ceiling | Unlimited (zero means no count limit) |
| Free-margin allocation | At most 80% of live available free margin |
| Preferred minimum volume | 0.10 lots when risk, margin and broker rules allow; otherwise smaller |
| Minimum reward/risk | 1.50R, with timeframe-specific target caps |
| Stop-loss | Mandatory structural stop |

The unlimited setting removes the artificial two-position bottleneck; it does not remove risk or margin sizing. Every new order is sized from the current balance, structural stop distance, live free margin and broker volume constraints. A 0.10-lot preference is not forced when it would exceed the per-trade risk budget or available margin. Several positions can still accumulate more than 3% combined stop risk because the 3% rule is per trade, not a portfolio-wide cap. The demo profile also disables the daily-loss and peak-equity drawdown pauses; the account's real margin, spread, slippage, fresh-quote, broker-permission, mandatory-stop and emergency-stop checks remain in force. These are demo settings, not evidence of profitability.

## 7. Dashboard controls

**Start AutoTrading** — Runs the persistent autonomous engine after preflight. It evaluates XAUUSD, opens eligible positions and manages positions recorded as BULLIONYX-owned.

**Pause Entries** — Stops new entries while the runner continues to monitor existing positions, reconcile trades and apply eligible position-management logic.

**Resume Entries** — Restarts new-entry scanning in an active session, provided the emergency stop is clear and all risk gates pass.

**Stop Automation** — Stops the runner after its current cycle. It does not submit forced market closes. Existing positions remain open at MT5 with their current broker-side SL/TP. AI thesis reviews and trailing management pause until automation is started again. Inspect open positions directly in MT5 before leaving them unattended.

**Emergency Stop** — Immediately halts autonomous activity and blocks new entries. It does not submit forced close orders. Inspect all open MT5 positions and their broker-side protection directly.

**Terminate entire engine** — Shuts down the foreground supervisor and all BULLIONYX-owned local services, including dashboard, APIs, an owned PostgreSQL Compose service, MT5 bridge and manager-owned MT5 terminal. It is equivalent to Ctrl+C in the launcher terminal. It does not force-close broker positions.

A stop-loss is not a guarantee against gaps, execution slippage, broker outages or other market risks. Keep the terminal, bridge, network and computer running while the engine is active.

## 8. Stop the platform

Use **Stop Automation** in the dashboard to stop only the engine while leaving the platform open.

To stop the complete local platform, use any one of these controls:

- Press **Ctrl+C** in the foreground launcher terminal.
- Select **Terminate entire engine** in the dashboard and confirm.
- From a second terminal, run `./launch.sh stop`.

All three request shutdown from the same foreground supervisor. It first asks the autonomous runner (including a legacy standalone trader, if one is still recorded) to stop and waits for the current cycle to finish (bounded wait), then stops the dashboard, research API, optional MCP, any PostgreSQL Compose service started by this launcher, the MT5 bridge and the MT5 terminal/Wine process started and recorded by this project manager. A PostgreSQL instance that was already running is marked external and left alone. The terminal shutdown uses the configured `WINEPREFIX`; keep that prefix dedicated to the BULLIONYX-managed MT5 terminal. An MT5 instance or bridge that was already running externally is deliberately left untouched because BULLIONYX does not own its process.

The dashboard's **Terminate entire engine** control signals the supervisor rather than trying to terminate the dashboard from inside its own request handler. The supervisor then completes the same orderly shutdown as Ctrl+C.

Open positions are not force-closed. They remain at the broker with their existing broker-side SL/TP; terminating the local platform also stops BULLIONYX AI review and trailing management. Check MT5 positions and protection before leaving the machine unattended.

## 9. Status and logs

```bash
./launch.sh status
./launch.sh logs dashboard
./launch.sh logs rag-api
./launch.sh logs mt5-bridge
./launch.sh logs mt5-terminal
```

During a foreground run, all service logs are already streamed into the launcher terminal. Dashboard state is pushed over WebSocket for live market updates; REST controls acknowledge their actual server result and show local command feedback. Server logs record control-route response time in milliseconds as `DASHBOARD CONTROL ... in N.ms`. This is API handling latency, not a promise that broker execution, MT5 terminal IPC or AI inference always completes in milliseconds. Those operations remain bounded by the broker, network, provider and configured timeouts.

The dashboard exposes the runner state at `/api/v1/runner/status`, MT5 synchronization at `/api/v1/connection`, and AI activity at `/api/v1/ai/activity`. Runner status includes target and observed scan intervals, last scan/cycle durations, scanner health, per-strategy evaluations, data gaps and evaluation-history counts. Repeated polling of an unchanged event does not create duplicate evaluation records. The latest retained evaluation records are available at `GET /api/v1/strategy/radar/history?limit=100` (maximum 1,500 retained events). The AI Trader chat can explain the current market thesis, active positions, risk state, entry pauses and execution outcomes; Groq chat availability is separate from the deterministic radar's entry decision path.

## 10. Interpreting results

A profitable five-hour demo run is useful evidence that the software and broker path operated during that test window. It does not establish a stable long-term edge or guarantee future returns. Track realised P/L separately from floating equity, include spread, swaps, commissions and slippage, and evaluate performance across changing market regimes before considering any change in account type or risk limits.
