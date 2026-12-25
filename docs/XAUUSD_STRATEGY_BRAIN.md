# BULLIONYX XAUUSD Strategy Brain

## Objective and limits

The Strategy Brain is a deterministic XAUUSD setup radar. It broadens market coverage beyond a single periodic language-model opinion and ensures completed bars are evaluated on the timeframe boundaries relevant to each strategy.

It does not promise that every opportunity can be captured. A polling application cannot guarantee zero missed trades: terminal outages, broker disconnections, data-history gaps, price jumps, spread widening, network delay, market closure, order rejection and slippage remain possible. The engineering goal is to detect every eligible setup represented by the available broker feed, detect data gaps, retry safely and make signal transitions auditable.

The radar is initially shadow-only. It does not send orders, approve proposals, change risk limits, enable live trading or bypass the AI analyst. Candidate entry, stop and target levels are reference calculations for subsequent analysis, not broker instructions.

## Dataflow

    MT5 XAUUSD bid / ask and broker OHLC
                     |
                     v
       Per-timeframe bar-boundary poller
        M5 / M15 / H1 / H4 / D1
                     |
                     v
       Completed-bar and data-quality gate
      UTC timestamps, freshness, OHLC sanity,
       duplicate / stale / missing-bar checks
                     |
                     v
       25-rule deterministic strategy radar
                     |
                     v
      IDLE -> ARMED -> TRIGGERED -> INVALIDATED
                     |
             persistent journal state
                     |
                     v
      Strategy radar activity / audit record
                     |
                     v
        DecisionEngine adds fresh triggered
            candidates to AI evidence
                     |
                     v
        AI proposal + deterministic risk
          + demo-only execution gates
                     |
                     v
           MT5 demo execution only

The radar and market-intelligence refresh run separately from the LLM's scheduled review. RSS, FRED, BLS, CFTC and GDELT requests do not run inside the MT5 scanning loop. A slow or failed news request must not block candle evaluation.

## How bar detection works

- Each timeframe is refreshed on its own time bucket. An M5 boundary does not require an H4 refresh.
- The radar removes the forming candle. It uses only completed broker candles.
- It validates positive finite OHLC values, candle structure, unique timestamps and freshness.
- It stores each strategy state in the trading journal.
- A signal key contains strategy identifier, direction, timeframe and source-bar timestamp. Repeated polls of the same bar do not create duplicate trigger events.
- ARMED candidates are visible before a completed trigger. TRIGGERED candidates include source timestamp, reference entry, stop, target, reward-to-risk and rationale.
- A candidate expires when its source bar is no longer fresh. An old candidate is not reused as a new trade signal.
- Missing or stale market data is a scanner-health problem, not a reason to manufacture a price or substitute an unrelated external feed.

## Strategy catalogue and implementation status

The catalogue contains 25 stable strategy identifiers. The first deterministic radar implements the rules that can reasonably be derived from the XAUUSD broker candles already available.

| ID | Strategy | Radar status | Required data |
|---|---|---|---|
| S01 | Daily SMA 50/100 directional crossover | Active | D1 XAUUSD |
| S02 | H4 EMA200 slope + EMA50 pullback | Active with ARMED state | H4 XAUUSD |
| S03 | H4 9 SMA / 20 EMA ATR-trailing momentum | Active | H4 XAUUSD |
| S04 | H1 20/50/190 EMA alignment | Active | H1 XAUUSD |
| S05 | H4 RSI(14) midline continuation | Active | H4 XAUUSD |
| S06 | Previous-day liquidity sweep + displacement + FVG | Active with ARMED state | M5 and D1 XAUUSD |
| S07 | Order-block retest + structure-break proxy | Active | H1 XAUUSD |
| S08 | London / New York kill-zone reversal | Active | M5 XAUUSD and DST-aware New York clock |
| S09 | 78.6% impulse retracement | Active | H4 XAUUSD |
| S10 | Monday initial range / Tuesday-Wednesday expansion | Active | D1 XAUUSD |
| S11 | Asian-session range breakout | Active with ARMED state | M15 XAUUSD; 00:00–07:00 UTC Asian range and London-local 07:00–12:00 entry window |
| S12 | Bollinger / ATR squeeze expansion | Active | H1 XAUUSD |
| S13 | Trendline + horizontal confluence break | Research-only | Objective pivot and line-fitting specification still needed |
| S14 | EMA190 + daily swing breakout | Active | D1 XAUUSD |
| S15 | DXY / gold divergence | Data-dependent | Correct DXY time series, timestamps and correlation quality |
| S16 | 10-year TIPS real-yield regime | Context-only | FRED DFII10 and nominal/breakeven context; not a tick trigger |
| S17 | Gold / silver confirmation | Data-dependent | XAG reference series; execution remains XAUUSD-only |
| S18 | Post-CPI / NFP second-wave response | Data-dependent | Event timestamp, actual, consensus, first print and verified source |
| S19 | Session VWAP volatility-adjusted reversion | Active, tick-volume proxy | M5 XAUUSD; broker tick volume is not consolidated exchange volume |
| S20 | First-touch psychological round-number rejection | Active | H1 XAUUSD; no touch in the prior 10 completed D1 sessions |
| S21 | Donchian / Turtle 20- and 55-day breakout | Active | D1 XAUUSD |
| S22 | LBMA auction-fix anomaly | Data-dependent | Official auction benchmark values and eligible use |
| S23 | NR7 daily compression breakout | Active | D1 and M15 XAUUSD |
| S24 | XAU/XAG cointegration / Ornstein-Uhlenbeck spread | Data-dependent | Silver price history, cointegration and stationarity validation |
| S25 | Volatility-adaptive allocator | Context-only | Realized XAUUSD ATR percentile; explicitly not GVZ |

“Active” means a rule is implemented for shadow candidate detection. It does not mean that the rule is profitable, calibrated or authorized for autonomous orders. Each strategy still needs realistic backtesting and forward validation.

## Candidate construction

The radar computes a reference plan only when the rule has a defined direction and structural invalidation. Reference prices are anchored to completed-bar data and subsequently revalidated against the live broker quote. The DecisionEngine and existing execution/risk modules remain responsible for executable-side pricing, broker point value, contract size, lot normalization, stop validity, spread and margin checks.

No strategy may:
- Remove or widen a broker-side stop without the existing deterministic execution rules.
- Override daily-loss, equity drawdown, exposure, position-count or emergency shutdown limits.
- Trade a non-XAUUSD instrument.
- Reuse a stale signal after data failure or Groq cooldown.
- Treat model confidence as a statistically calibrated probability of winning.
- Convert an ARMED state into an order.

## Integration with the AI analyst

Fresh TRIGGERED candidates are appended to the fundamental evidence supplied to the existing AI analyst. The evidence includes strategy ID, timeframe, direction, source-bar time, age, reference levels and rationale. Candidate evidence is explicitly labelled unvalidated. ARMED states are logged for the dashboard but are not represented as executable trade recommendations.

The AI analyst remains the proposal decision-maker when AI trading is enabled. If it is unavailable, over quota, supplied with incomplete data or unable to verify required news context, the existing fail-safe NO_TRADE behaviour remains. No cached directional signal is reused as a substitute.

The deterministic risk engine remains the final authority for position sizing and trade eligibility. Strategy radar volatility is contextual only and does not directly override the existing account risk settings.

## Market-data and macro overlays

The free-source ingestion layer adds official central-bank/statistical RSS and BLS macro observations, while retaining FRED, CFTC and GDELT. Refresh schedules are independent of the trade loop. Provider failures are recorded as degraded or unavailable, not silently treated as zero values or unchanged live conditions.

Important distinctions:
- FRED DTWEXBGS is a broad nominal dollar index, not ICE DXY.
- FRED DFII10 is a daily real-yield series, not a streaming Treasury quote.
- CFTC COT is weekly futures-only positioning, not spot positioning.
- GDELT is discovery metadata, not verified news impact.
- MT5 volume on many OTC CFD feeds is tick volume; it is not centralized COMEX volume.
- ATR percentile is realized volatility. It is not option-implied GVZ.
- Government releases generally do not publish market consensus forecasts.

## Validation required before any rule is promoted

For every strategy ID, preserve raw signals—including signals that did not lead to an entry—and record:

- Broker, symbol specification, spread and tick value.
- Timeframe, completed-bar timestamps, quote timestamp and data freshness.
- Trigger and invalidation levels; entry type; stop and target.
- Commission, spread, slippage, swap/financing and missed-fill assumptions.
- Strategy identifier, parameter version, regime, session and event context.
- Candidate time, order-submission time, fill time and actual fill price, if a demo order is later authorized.
- Rejected, expired, duplicate, stale and data-unavailable events.

Use chronological train/validation/test splits, walk-forward testing, realistic spreads and slippage, out-of-sample results and Monte Carlo stress. Track expectancy after costs, profit factor, max drawdown, turnover, exposure, average adverse/favourable excursion, fill rate and return distributions. Account for multiple trials and parameter selection; a high in-sample Sharpe alone is not evidence of a durable edge.

Do not promote a rule to execution because it has a persuasive label such as “institutional”, “smart money” or “high probability”. Require positive net expectancy across unseen periods and stable behaviour across regimes.

## Operations and safety

- Keep BROKER_TYPE=mt5_demo for testing.
- Keep ALLOW_LIVE_TRADING=false.
- Keep EMERGENCY_SHUTDOWN=false only when the owner has intentionally not activated the kill switch.
- Keep autonomous demo execution subject to the existing explicit demo opt-ins, verified demo server/account, account-owner controls and deterministic risk preflight.
- Do not increase current risk limits to compensate for more signals.
- Monitor scanner health, last completed candle per timeframe, quote age, spread, data errors, candidate transitions and runner heartbeat.
- A terminal/VPS heartbeat must be observed externally; a crashed terminal cannot report its own failure.
- If data freshness or broker connectivity fails, suppress new entries and preserve broker-side SL/TP for any open position.

The intended result is broader and more observable setup discovery—not a guarantee of profit or zero missed fills.
