# BULLIONYX — Five-hour XAUUSD demo trial

This runbook is for the **MT5 demo account only**. The trial is an autonomous XAUUSD session, not a promise that a trade or profit will occur. The analyst may correctly report NO ENTRY when its evidence, market conditions or execution checks do not justify a position.

## 1. Required environment

Keep the local `.env` file private. Use **one active Groq account credential** for this BULLIONYX deployment:

```dotenv
LLM_PROVIDER=groq
GROQ_API_KEY=your_single_groq_account_key
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_MODEL=openai/gpt-oss-20b

AI_TRADER_ENABLED=true
AI_ANALYSIS_INTERVAL_SECONDS=900
AI_NEWS_REFRESH_SECONDS=1800
AI_NEWS_POLL_SECONDS=300
AI_MIN_REVIEW_INTERVAL_SECONDS=300
AI_POSITION_REVIEW_INTERVAL_SECONDS=1800
AI_MAX_CONCURRENT_GROQ_REQUESTS=2
AI_ORG_MAX_RPM=6
AI_ORG_MAX_RPD=80
AI_ORG_MAX_TPM=6500
AI_ORG_MAX_TPD=180000

BROKER_TYPE=mt5_demo
MT5_SERVER=MetaQuotes-Demo
MT5_SYMBOL=XAUUSD
ALLOW_LIVE_TRADING=false
REQUIRE_HUMAN_APPROVAL=false
BULLIONYX_ENABLE_DEMO_TRADING=true
BULLIONYX_ENABLE_AUTONOMOUS_DEMO=true
```

**Set `REQUIRE_HUMAN_APPROVAL=false` for this deployment.** This setting disables per-order human approval. Autonomous execution is still restricted to the isolated MT5 demo runner and requires both `BULLIONYX_ENABLE_DEMO_TRADING=true` and `BULLIONYX_ENABLE_AUTONOMOUS_DEMO=true`. Each autonomous proposal must carry the runner's per-proposal journal authorization. The broker must be MT5 demo-only, the actual server must exactly match `MT5_SERVER`, terminal Algo Trading must be enabled, and `ALLOW_LIVE_TRADING=false` is mandatory. Deterministic risk, spread, slippage, stop-loss, drawdown and emergency-stop gates remain active.

Do not configure `GROQ_API_KEY_1..4`, `GROQ_API_KEYS`, or several different `LLM_API_KEY_n` values in this deployment. The application rejects multiple-account pooling. Groq's published acceptable-use policy prohibits orchestrating multiple accounts or organisations to exceed published limits. Use one account's permitted quota, keep requests inside the shared local budget, and upgrade/request higher limits through the provider if the workload needs more capacity.

The local SQLite quota ledger is shared by the trader and dashboard processes. It conservatively tracks requests/tokens, applies provider cooldowns after HTTP 429, respects retry-after headers and avoids automatic retries that could multiply load. Two bounded in-flight request slots allow the trader and owner chat to remain responsive while sharing the same account budget.

Use the exact demo server name displayed in MT5. Keep the MT5 terminal open and logged into the intended demo account. Enable the MT5 **Algo Trading** control and **Tools → Options → Expert Advisors → Allow algorithmic trading**. Confirm the local MT5 bridge is running and reachable on the configured host/port. Do not change the configured slippage limit to force an order through.

## 2. Update and validate the repository

From the project directory:

```bash
cd ~/bullionyx
git pull --ff-only origin main
source .venv/bin/activate
python -m compileall -q gie scripts tests
pytest -q
```

The local test suite and broker preflight are the validation gates for this machine. No remote CI result is assumed.

## 3. Run the non-trading preflight

```bash
python scripts/run_xauusd_5h_demo.py --preflight-only
```

This acquires the session lock, verifies the MT5 demo server and terminal permissions, checks that there are no existing XAUUSD positions or pending orders, checks fresh broker quotes and M5/M15/H1/H4 history, probes the configured Groq credential against the selected model, performs Groq browser research, and tests the exact structured trade-decision schema.

It **does not submit an order**. Do not proceed if it exits non-zero or reports missing/invalid Groq credentials, a rate limit, unavailable news search, stale market data or disabled MT5 trading permissions.

## 4. Verify broker order submission separately

Analysis preflight is not proof that MT5 will accept an order. To test the broker execution path, use the one-shot 0.01-lot demo test:

```bash
python scripts/test_xauusd_demo_entry.py \
  --direction BUY \
  --stop-distance-usd 5 \
  --target-distance-usd 7.5 \
  --confirm-demo-order
```

This sends one market order only after the explicit confirmation flag, verifies the broker response and resulting position, and attaches both SL and TP. The test is deliberately one-shot; if the outcome is ambiguous or rejected, do not rerun it automatically. Inspect MT5 positions, orders and account history first.

The smoke-test position remains open with its protective stops. **Close that test position manually in MT5 and confirm there are no XAUUSD pending orders before starting the isolated five-hour session.** The standalone trial intentionally refuses to start when any pre-existing XAUUSD exposure is present.

## 5. Start the full BULLIONYX stack with one command

Make the launcher executable once:

```bash
chmod +x launch.sh
```

For the five-hour autonomous demo run:

```bash
./launch.sh start --hours 5 --poll-seconds 10
```

The supervisor checks/starts PostgreSQL (Docker Compose), starts or reuses the MT5 terminal and RPyC bridge, starts the research API and trading dashboard, runs the non-trading preflight, and only then starts the autonomous XAUUSD runner. The MCP server is optional; enable `BULLIONYX_START_MCP=true` and configure OAuth credentials to include it.

For MT5 auto-start, `.env` can include:

```dotenv
WINEPREFIX=/absolute/path/to/your/wine/prefix
MT5_TERMINAL_PATH=/absolute/path/to/terminal64.exe
MT5_SERVER_EXE=/absolute/path/to/mt5server.exe
BULLIONYX_START_POSTGRES=true
BULLIONYX_START_RAG_API=true
BULLIONYX_START_MCP=false
```

The launcher also checks the common default Wine installation locations. Set the two MT5 executable paths explicitly if your installation differs. Keep MT5 logged into the intended demo account and ensure Algo Trading is enabled. The RPyC server normally listens on port 18812. If the bridge is already running, the launcher reuses it rather than starting a duplicate.

Useful lifecycle commands:

```bash
./launch.sh status
./launch.sh logs trader
./launch.sh logs dashboard
./launch.sh logs mt5-bridge
./launch.sh stop
```

The supervisor performs the non-trading preflight itself. It refuses to start the trader if the preflight fails. For a standalone preflight without starting the stack/session, run:

```bash
python scripts/run_xauusd_5h_demo.py --preflight-only
```

The autonomous runner acquires a system sleep inhibitor for the session and refuses to start if `systemd-inhibit` is unavailable. Keep the machine, MT5 terminal and bridge online throughout the trial. The runner applies these maximum trial caps, even if the general configuration is higher:

- Risk per trade: 0.25% of equity.
- Daily loss stop: 1%.
- Peak-to-trough drawdown stop: 2%.
- Maximum simultaneous XAUUSD positions: 1.
- Maximum total exposure: 10%.
- Mandatory stop-loss and the configured spread/slippage/reward-risk gates remain active.

The trial ends after five hours or an owner stop request. A normal stop closes only trades opened and tracked by this BULLIONYX session, after broker reconciliation and safety checks. The emergency stop halts new autonomous activity but does not send new close orders; inspect any remaining MT5 positions immediately and rely on their broker-side SL/TP until handled.

## 6. Trader chat and controls

The one-command launcher starts the dashboard and AI Trader chat automatically. Open:

- Trading terminal: **http://127.0.0.1:8001/**
- AI Trader chat: **http://127.0.0.1:8001/ai**

The AI Trader page is a persistent two-way conversation. It receives new engine activity over a live WebSocket and also retains chat history and activity in the journal. Ask about current thesis, no-entry decisions, position management, trades, performance, risk state and upcoming catalysts. Keep the dashboard bound to localhost; do not expose the unauthenticated local dashboard directly to the public internet. Enable browser notifications in the console to receive desktop alerts while the page remains open.

Ask BULLIONYX what it has done, its current market thesis, why it is waiting, its latest confidence, positions, execution outcomes, risk status, news catalysts and session statistics. To save durable guidance for subsequent reviews, begin a message with `Advice:`, `Guidance:` or `For future trades:`. Guidance cannot override hard risk limits or authorize live trading.

The controls have distinct effects:

- **Pause entries**: stops new entries but keeps managing existing positions.
- **Resume entries**: resumes scanning only in an active session and only if the kill switch is clear.
- **Stop session**: orderly shutdown; closes only positions owned by this session when broker checks pass.
- **Emergency stop**: halts new autonomous trading immediately; it does not automatically close positions.

## 7. Logs and final report

The supervisor writes service logs under `data/runtime/logs/`; use `./launch.sh logs trader`, `./launch.sh logs dashboard` or `./launch.sh logs mt5-bridge` to follow them. The trader also writes timestamped logs, JSONL event records and a final JSON report beneath `data/overnight/`. Preserve these files. The final report records analysis cycles, NO ENTRY decisions, proposed trades, executions, closed positions, realised session P/L, equity change, errors and the latest AI analysis.

Run `./launch.sh stop` for an orderly shutdown. It requests the trader to stop, allows the trader's session cleanup to run, and then stops the launcher-managed MCP, dashboard, research API and MT5 bridge. It deliberately leaves the MetaTrader desktop terminal open for account inspection. Any positions still open after shutdown must be checked in MT5.

A successful preflight and a verified smoke-test fill establish that the dependencies and order path worked at the time of testing. They do not guarantee that market conditions will produce an eligible setup, that every later broker request will fill, or that the system will be profitable.
