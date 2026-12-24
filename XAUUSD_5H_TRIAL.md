# BULLIONYX — Five-hour XAUUSD demo trial

This runbook is for the **MT5 demo account only**. The trial is an autonomous XAUUSD session, not a promise that a trade or profit will occur. The analyst may correctly report NO ENTRY when its evidence, market conditions or execution checks do not justify a position.

## 1. Required environment

Keep the local `.env` file private and never paste API keys into chat, logs, screenshots or GitHub. Configure four distinct Groq account credentials:

```dotenv
LLM_PROVIDER=groq
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_MODEL=openai/gpt-oss-20b
GROQ_API_KEY_1=your_first_account_key
GROQ_API_KEY_2=your_second_account_key
GROQ_API_KEY_3=your_third_account_key
GROQ_API_KEY_4=your_fourth_account_key

AI_TRADER_ENABLED=true
AI_ANALYSIS_INTERVAL_SECONDS=300
AI_NEWS_REFRESH_SECONDS=1800
AI_NEWS_POLL_SECONDS=300
AI_MAX_CONCURRENT_GROQ_REQUESTS=4

BROKER_TYPE=mt5_demo
MT5_SERVER=MetaQuotes-Demo
MT5_SYMBOL=XAUUSD
ALLOW_LIVE_TRADING=false
REQUIRE_HUMAN_APPROVAL=true
BULLIONYX_ENABLE_DEMO_TRADING=true
BULLIONYX_ENABLE_AUTONOMOUS_DEMO=true
```

Use the exact demo server name displayed in MT5. The four credentials must be unique and belong to the four separate Groq accounts you intend to use. BULLIONYX gives each configured credential its own local quota ledger, health state and failover path. Provider-side limits still apply to each account.

Keep the MT5 terminal open and logged into the intended demo account. Enable the MT5 **Algo Trading** control and **Tools → Options → Expert Advisors → Allow algorithmic trading**. Confirm the local MT5 bridge is running and reachable on the configured host/port. Do not change the configured slippage limit to force an order through.

## 2. Update and validate the repository

From the project directory:

```bash
cd ~/bullionyx
git pull --ff-only origin main
source .venv/bin/activate
python -m compileall -q gie scripts tests
pytest -q
```

The repository's GitHub Actions checks must also pass. The AI release-gate workflow tests structured analyst validation and the independent Groq-account pool without placing trades.

## 3. Run the non-trading preflight

```bash
python scripts/run_xauusd_5h_demo.py --preflight-only
```

This acquires the session lock, verifies the MT5 demo server and terminal permissions, checks that there are no existing XAUUSD positions or pending orders, checks fresh broker quotes and M5/M15/H1/H4 history, probes all four Groq credentials against the configured model, performs Groq browser research, and tests the exact structured trade-decision schema.

It **does not submit an order**. Do not proceed if it exits non-zero or reports any Groq account as unverified, rate-limited, disabled or unavailable.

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

## 5. Start the five-hour trial

```bash
python scripts/run_xauusd_5h_demo.py --hours 5 --poll-seconds 10
```

The launcher acquires a system sleep inhibitor for the session and refuses to start if `systemd-inhibit` is unavailable. Keep the terminal process running and keep the MT5 terminal/bridge online. The launcher applies these maximum trial caps, even if the general configuration is higher:

- Risk per trade: 0.25% of equity.
- Daily loss stop: 1%.
- Peak-to-trough drawdown stop: 2%.
- Maximum simultaneous XAUUSD positions: 1.
- Maximum total exposure: 10%.
- Mandatory stop-loss and the configured spread/slippage/reward-risk gates remain active.

The trial ends after five hours or an owner stop request. A normal stop closes only trades opened and tracked by this BULLIONYX session, after broker reconciliation and safety checks. The emergency stop halts new autonomous activity but does not send new close orders; inspect any remaining MT5 positions immediately and rely on their broker-side SL/TP until handled.

## 6. Trader chat and controls

In a separate terminal, start the local console:

```bash
gie trade-dashboard --host 127.0.0.1 --port 8001
```

Open **http://127.0.0.1:8001/ai**. Keep it bound to localhost; do not expose the unauthenticated local dashboard directly to the public internet. Enable browser notifications in the console to receive desktop alerts while the page remains open.

Ask BULLIONYX what it has done, its current market thesis, why it is waiting, its latest confidence, positions, execution outcomes, risk status, news catalysts and session statistics. To save durable guidance for subsequent reviews, begin a message with `Advice:`, `Guidance:` or `For future trades:`. Guidance cannot override hard risk limits or authorize live trading.

The controls have distinct effects:

- **Pause entries**: stops new entries but keeps managing existing positions.
- **Resume entries**: resumes scanning only in an active session and only if the kill switch is clear.
- **Stop session**: orderly shutdown; closes only positions owned by this session when broker checks pass.
- **Emergency stop**: halts new autonomous trading immediately; it does not automatically close positions.

## 7. Logs and final report

The launcher writes timestamped logs, JSONL event records and a final JSON report beneath `data/overnight/`. Preserve these files. The final report records analysis cycles, NO ENTRY decisions, proposed trades, executions, closed positions, realized session P/L, equity change, errors and the latest AI analysis.

A successful preflight and a verified smoke-test fill establish that the dependencies and order path worked at the time of testing. They do not guarantee that market conditions will produce an eligible setup, that every later broker request will fill, or that the system will be profitable.
