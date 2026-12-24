# BULLIONYX AI Trader — Operations

## What changed

The Groq analyst is now the primary XAUUSD decision-maker when AI_TRADER_ENABLED=true. It receives closed MT5 broker candles for M1 (when available), M5, M15, H1 and H4, the current broker bid/ask and spread, instrument details, stored macro/CFTC assessment, a cached web-news briefing and selected RAG passages.

The analyst returns a strict JSON decision: BUY, SELL or NO_TRADE, setup type, model conviction, stop distance, target distance, thesis, entry trigger, invalidation, catalysts and supporting/opposing factors. It does not supply lot size.

BULLIONYX then:
1. Anchors a proposed market entry to the current MT5 ask (BUY) or bid (SELL).
2. Checks model conviction, closed-candle ATR, stop distance and minimum reward/risk.
3. Computes volume from account equity, the configured risk ceiling and actual broker instrument specifications.
4. Runs the existing deterministic RiskEngine and demo-account preflight.
5. Submits only through the demo-only MT5 execution adapter, with mandatory SL/TP and broker-side execution checks.
6. Monitors positions and applies the configured break-even/trailing-stop rules.

If the LLM fails, the market data is incomplete, its proposal fails plan validation, or the deterministic risk engine rejects it, BULLIONYX does not silently revert to the old weighted-rule strategy and does not manufacture a trade.

## Groq configuration

Use exactly one Groq API key for this BULLIONYX deployment. Groq's Acceptable Use Policy prohibits registering multiple accounts or orchestrating usage across organisations to get around published rate limits. Project RPM/RPD limits can be configured within one organisation, but organisation-wide token ceilings still apply. See the official [Groq rate-limit documentation](https://console.groq.com/docs/rate-limits), [project documentation](https://console.groq.com/docs/projects) and [Acceptable Use Policy](https://console.groq.com/docs/legal/ai-policy).

Never put keys in GitHub, a chat message, screenshots or this repository.

In the project directory, edit the local .env file:

    cd ~/bullionyx
    nano .env

Set or confirm these values:

    LLM_PROVIDER=groq
    GROQ_API_KEY=YOUR_SELECTED_ACCOUNT_KEY
    LLM_BASE_URL=https://api.groq.com/openai/v1
    LLM_MODEL=openai/gpt-oss-20b

    AI_TRADER_ENABLED=true
    AI_MIN_CONFIDENCE=0.62
    AI_MAX_STOP_ATR=3.5
    AI_ANALYSIS_INTERVAL_SECONDS=900
    AI_NEWS_REFRESH_SECONDS=1800
    AI_NEWS_POLL_SECONDS=300
    AI_MIN_REVIEW_INTERVAL_SECONDS=300
    AI_POSITION_REVIEW_INTERVAL_SECONDS=1800
    AI_EXIT_MIN_CONFIDENCE=0.80
    AI_EVENT_ATR_FRACTION=0.35
    AI_ORG_MAX_RPM=6
    AI_ORG_MAX_RPD=80
    AI_ORG_MAX_TPM=6500
    AI_ORG_MAX_TPD=180000
    AI_MAX_CONCURRENT_GROQ_REQUESTS=2
    AI_LLM_TIMEOUT_SECONDS=45

The default scheduled AI review runs every 15 minutes, with earlier reviews triggered by a material M5 structure/momentum shift, ATR-scaled price displacement, spread expansion, volatility-regime change or newly discovered gold-market headlines. A five-minute minimum gap prevents repeated calls during fast markets. GDELT article discovery is polled every five minutes; Groq browser research is refreshed at most every 30 minutes and sooner when new headlines arrive. Open XAUUSD positions receive separate structured hold/close reviews about once every 30 minutes, while broker-side SL/TP and deterministic trailing protection continue every runner cycle. A local request/token ledger and bounded concurrency protect the selected account's limits. Tune these intervals and quota caps only to the limits displayed in your selected Groq account.

The live web-news briefing and structured trade decision are separate API requests. Groq browser search and strict JSON-schema output are not combined in one request. The autonomous launcher verifies the selected API key/model and performs live browser-search and strict-schema preflight before allowing execution. GDELT article metadata is retained as secondary discovery context, not treated as verified article content.

## MT5 demo prerequisites

Keep these settings:

    BROKER_TYPE=mt5_demo
    MT5_SYMBOL=XAUUSD
    MT5_SYMBOLS=["XAUUSD"]
    MT5_SERVER=MetaQuotes-Demo
    ALLOW_LIVE_TRADING=false
    REQUIRE_HUMAN_APPROVAL=true
    EMERGENCY_SHUTDOWN=false

The existing demo write gates also require these explicit opt-in flags. Put them in the project-root `.env` file (or export them in the shell before launch):

    BULLIONYX_ENABLE_DEMO_TRADING=true
    BULLIONYX_ENABLE_AUTONOMOUS_DEMO=true

The application loads the project-root `.env` before evaluating these guarded flags; explicitly exported shell values take precedence. Keep both flags false except when preparing the isolated demo trial. Do not enable autonomous execution against a live account. The application forcibly restricts the instrument universe to XAUUSD.

Start the MT5 Wine bridge and verify that the MT5 terminal is logged into the intended demo account. In MT5, turn on Algo Trading and allow algorithmic trading under Tools → Options → Expert Advisors. The launcher checks the terminal API permission and the exact account server.

## Start the trader console

Start the local application from the project root:

    cd ~/bullionyx
    source .venv/bin/activate
    uvicorn gie.api:app --host 127.0.0.1 --port 8000

Open the AI trader chat and activity feed at:

    http://127.0.0.1:8000/dashboard/ai

The existing trading dashboard remains at:

    http://127.0.0.1:8000/dashboard

If you only need the trader console, it can also run independently of the research API:

    uvicorn gie.trading.dashboard:dashboard_app --host 127.0.0.1 --port 8001

Then open:

    http://127.0.0.1:8001/ai

Keep the console on your computer. The dashboard/chat endpoints currently do not provide user authentication; do not expose this service through a public tunnel, reverse proxy or public DNS. The AI page offers optional browser desktop alerts. Click Enable alerts and leave the local page open to receive notifications while it is in the background. The Groq status label shows the selected account's readiness. Configure only one active key; the application rejects multiple distinct keys rather than pooling different accounts.

You can ask the trader questions such as:
- What have you done so far?
- Why did you choose no entry?
- What is the next setup you are monitoring?
- Show me the open position, risk and current P/L.
- Summarise the session statistics and all rejected proposals.

To store strategy advice for future analysis, prefix a message with ADVICE:. Advice is retained as context but cannot change hard risk controls or authorize unsafe execution.

Controls: Pause new entries leaves position monitoring active. Resume only resumes an already-running session. Stop session requests an orderly shutdown and closes only positions opened by that BULLIONYX session. Emergency stop halts autonomous activity without submitting new close orders; inspect MT5 immediately and rely on the broker-side SL/TP already attached to any open position.

## Run the autonomous demo

Do not start the runner from old instructions or an old terminal process. Pull the latest main first:

    cd ~/bullionyx
    git pull origin main
    source .venv/bin/activate
    python -m compileall -q gie scripts/run_xauusd_5h_demo.py
    pytest -q

Before enabling autonomous execution, run the no-order preflight:

    python scripts/run_xauusd_5h_demo.py --preflight-only

This checks the configured single Groq account/model, browser research and strict decision schema, along with the MT5 demo server, Algo Trading permission, XAUUSD quote and candle history. It does not submit a trade. Resolve every reported issue before starting a trading session.

Then start the autonomous demo trader. It runs indefinitely until you request an orderly stop or emergency stop:

    python scripts/run_xauusd_5h_demo.py --poll-seconds 10

An optional timed run remains available through --hours, but zero (the default) runs indefinitely. The launcher refuses to start unless:
- broker type is MT5 demo, the exact intended demo server matches, and live trading remains disabled;
- autonomous-demo and demo-write opt-in flags are set;
- MT5 terminal Algo Trading/API permission is enabled;
- XAUUSD quote/candles are available and the spread passes;
- there are no pre-existing XAUUSD positions or pending orders;
- Groq structured output and live browser news search pass preflight.

The autonomous script tightens risk to at most 0.25% of equity per trade, 1% daily loss, 2% drawdown, one simultaneous position and 10% total exposure. Your repository-level limits may make these caps tighter, never looser. The same cross-process file lock is used by the standalone script and dashboard runner, preventing two autonomous engines from controlling the same XAUUSD account at once. It logs events and creates a final JSON report under data/overnight/. An orderly Stop session closes only positions opened by that BULLIONYX session through the guarded MT5 close path; it does not touch unrelated positions. Emergency stop halts the runner without submitting new closes. Open broker-side SL/TP remain in place; inspect MT5 immediately after an emergency stop.

## Important operating notes

- Model conviction is not a statistically calibrated probability of winning.
- NO_TRADE is a valid decision. The system does not guarantee a minimum trade count or profit.
- Macro indicators such as FRED and CFTC are slower-frequency context. The broker MT5 candles and quote remain the execution source of truth.
- GDELT stores article metadata. The Groq browser-search briefing is the separate live research layer.
- Chat can explain the recorded activity and current snapshot. It cannot submit, approve, alter or close broker orders.
- Previous diagnostic order tests were not proof of a successful fill. Verify actual fills, attached SL/TP, and position management from the MT5 terminal before relying on an unattended session.
- If Groq quota is exceeded or its service is unavailable, the AI path fails closed and reports no new entry; it does not switch to the old fixed-rule signal generator.
