# BULLIONYX XAUUSD Strategy Brain

## Objective and limits

The Strategy Brain is a deterministic XAUUSD setup radar. It broadens market coverage beyond a single periodic language-model opinion and ensures completed bars are evaluated on the timeframe boundaries relevant to each strategy.

It does not promise that every opportunity can be captured. A polling application cannot guarantee zero missed trades: terminal outages, broker disconnections, data-history gaps, price jumps, spread widening, network delay, market closure, order rejection and slippage remain possible. The engineering goal is to detect every eligible setup represented by the available broker feed, detect data gaps, retry safely and make signal transitions auditable.

The radar detects candidates from completed MT5 XAUUSD candles. In the autonomous MT5 demo profile, a fresh TRIGGERED candidate is converted directly into a deterministic proposal without a Groq decision. The proposal uses the live executable quote, retains the structural stop, preserves the strategy reference target where it is nearer, and applies timeframe-based target caps (M5 1.5R, M15 1.75R, H1 2.0R, H4 2.5R by default) before passing through the existing ExecutionEngine and RiskEngine checks. The radar cannot enable live trading or bypass demo-account, spread, margin, exposure, stop-loss or emergency-shutdown controls. ARMED candidates are never executable.

## Dataflow

    MT5 XAUUSD bid / ask and broker OHLC
                     |
                     v
       Independent one-second target poller
        M5 / M15 / H1 / H4 / D1 candles
                     |
                     v
       Completed-bar and data-quality gate
      OHLC sanity, timeframe freshness and
       per-strategy historical-data minimums
                     |
                     v
       26-rule deterministic strategy radar plus a separate 33-rule candlestick catalogue
                     |
                     v
      IDLE -> ARMED -> TRIGGERED -> INVALIDATED
                     |
             persistent journal state
                     |
             +-------+-------+
             |               |
             v               v
       Per-rule status   Fresh TRIGGERED
       and data gaps     candidate queue
                             |
                             v
                  Live quote + account + spec
                             |
                             v
             Timeframe-capped target proposal
                             |
                             v
                  ExecutionEngine + RiskEngine
                             |
                             v
                    MT5 demo execution only

The radar and market-intelligence refresh run separately from the LLM's scheduled review. RSS, FRED, BLS, CFTC and GDELT requests do not run inside the MT5 scanning loop. A slow or failed news request must not block candle evaluation.

## How bar detection works

- Each timeframe is refreshed on its own time bucket, aligned to the configured MT5 server UTC offset. An M5 boundary does not require an H4 refresh; H4 and D1 broker rollovers are not assumed to occur at UTC midnight.
- The radar removes the forming candle. It uses only completed broker candles.
- It validates positive finite OHLC values, candle structure, unique timestamps and freshness. Intraday bars use short timeframe-specific freshness limits; D1 history allows up to five calendar days so a valid pre-weekend or holiday session is not discarded on the next trading day.
- It stores each strategy state in the trading journal.
- A signal key uses the strategy's underlying event identity: crossover/source bar, breakout crossing, liquidity-sweep candle, order-block zone, Fibonacci impulse or once-per-session first touch. Repeated polls and subsequent candles within the same setup do not create duplicate trigger events.
- ARMED candidates are visible before a completed trigger. TRIGGERED candidates include source timestamp, reference entry, stop, target, reward-to-risk and rationale.
- A candidate expires when its source bar is no longer fresh. An old candidate is not reused as a new trade signal.
- Missing or stale market data is a scanner-health problem, not a reason to manufacture a price or substitute an unrelated external feed.
- Each of the 26 base catalogue entries exposes an evaluation state and reason: TRIGGERED, ARMED, NO_SETUP, BLOCKED_SPREAD, DATA_UNAVAILABLE, RESEARCH_ONLY, DATA_DEPENDENT or CONTEXT_ONLY. Readiness is evaluated against the minimum candle history required by that specific rule, not only a shared timeframe threshold.
- The separate 33-rule Candlestick Intelligence catalogue evaluates eleven candle-pattern/price-action families across M5, M15 and H1. It records each recognised formation as ARMED, TRIGGERED or REJECTED with a reason code; support/resistance watches remain visible before a candle trigger.
- H1 candles are fetched at 720 bars (approximately 30 trading days); H1 structural swing, trendline, Fibonacci and support/resistance calculations use up to the complete 720-bar validated series. Other timeframe fetch sizes remain unchanged.
- Every evaluation has an idempotent key based on its strategy state and source candle/event. The runner persists up to 1,500 changed evaluations in `xau_strategy_brain_evaluation_history`, including timestamps, data gaps, source bars and reasons. Unchanged polling of the same event does not create duplicate history rows.
- D1 signal expiry uses the same five-calendar-day grace period as D1 history validation, so a Friday daily signal is not discarded solely because the market was closed over a weekend.
- M5/M15/H1/H4/D1 refresh buckets use the configured MT5 server UTC offset, so H4/D1 refresh timing follows broker candle boundaries instead of assuming all bars roll over on UTC boundaries.
- Daily weekday logic (S10), session VWAP date grouping (S19) and S20 event deduplication use the configured broker calendar. S20 now detects a completed H1 sweep/rejection at a $50/$100 handle with RSI-slope support; it no longer requires a first-ever test across ten daily sessions or an extreme RSI reading. S11's Asian range remains explicitly UTC-based, and S08 remains New York-local/DST-aware.

## Strategy catalogue and implementation status

The base Strategy Brain contains 26 stable strategy identifiers, of which 18 are active deterministic entry rules. The separate Candlestick Intelligence catalogue contains 33 active rules: eleven candle/price-action families on each of M5, M15 and H1. The combined radar therefore reports 59 rules, 51 active. "Active" means deterministic detection code exists; it does not imply profitability or statistical validation.

| ID | Strategy | Radar status | Required data |
|---|---|---|---|
| S01 | Daily SMA 50/100 directional crossover | Active | D1 XAUUSD |
| S02 | H4 EMA200 slope + EMA50 pullback | Active with ARMED state | H4 XAUUSD |
| S03 | H4 9 SMA / 20 EMA ATR-trailing momentum | Active | H4 XAUUSD |
| S04 | H1 20/50/190 EMA alignment | Active | H1 XAUUSD |
| S05 | H4 RSI(14) midline continuation | Active | H4 XAUUSD |
| S06 | Previous-day liquidity sweep + displacement + FVG | Active with ARMED state | M5 and D1 XAUUSD |
| S07 | Stateful displacement + later order-block retest | Active, multi-candle state | H1 XAUUSD |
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
| S20 | Psychological handle sweep/rejection | Active | H1 XAUUSD; completed rejection and RSI slope support |
| S21 | Donchian / Turtle 20- and 55-day breakout | Active | D1 XAUUSD |
| S22 | LBMA auction-fix anomaly | Data-dependent | Official auction benchmark values and eligible use |
| S23 | NR7 daily compression breakout | Active | D1 and M15 XAUUSD |
| S24 | XAU/XAG cointegration / Ornstein-Uhlenbeck spread | Data-dependent | Silver price history, cointegration and stationarity validation |
| S25 | Volatility-adaptive allocator | Context-only | Realized XAUUSD ATR percentile; explicitly not GVZ |
| S26 | 20/50/190 EMA-aligned pullback continuation | Active | H1 XAUUSD; established EMA stack and completed EMA20/EMA50 retest/rejection |

“Active” means a rule has deterministic candidate-detection logic and required broker candle inputs. Eighteen of the 26 base strategies and all 33 candle-family/timeframe rules are active. This does not mean that a rule is profitable, calibrated or independently validated. They still require realistic backtesting and forward validation.

### Candlestick Intelligence catalogue

The candle catalogue uses the same completed MT5 OHLC snapshot but maintains its own candidate/watch state and diagnostics. Its 33 entries are eleven directional/confirmation families evaluated independently on M5, M15 and H1:

| Prefix | Pattern family | Confirmation |
|---|---|---|
| CB01 | Pin bar | Wick rejection with key-level/trend context |
| CB02 | Engulfing | Completed real-body engulfing at a key level or qualifying trend pullback |
| CB03 | Inside-bar false breakout | Sweep beyond a mother-bar boundary and close back inside the entire mother range |
| CB04 | Inside-bar breakout | Completed close beyond the mother-bar high/low, aligned with trend |
| CB05 | Tweezer top/bottom | Matched highs/lows and directional confirmation |
| CB06 | Morning/evening star | Three-candle reversal confirmed beyond the first candle's body midpoint |
| CB07 | Harami | Smaller real body contained within the preceding real body, with context |
| CB08 | Range false breakout | Sweep of a 12-bar range extreme and completed close back inside the full range |
| CB09 | Doji confirmation | A later completed directional candle closes beyond the doji midpoint; doji alone is only an ARMED observation |
| CB10 | Outside bar | Completed directional outside bar with contextual confirmation |
| CB11 | 20-bar range breakout | Completed close beyond the prior 20-bar range in the prevailing trend |

Every recognised pattern receives a decision record with ARMED, TRIGGERED or REJECTED, a stable reason code and explanation. Neutral dojis and inside-bar compression remain ARMED until confirmation. Ranging/choppy classification does not suppress a valid range-boundary rejection; mid-range patterns remain ineligible. Structural calculations use up to 720 available H1 bars. The dashboard displays nearby support/resistance watches, candidate states and rejection reasons beside the base Strategy Brain evaluation history.

## Candidate construction

The radar computes a reference plan only when the rule has a defined direction and structural invalidation. Reference prices are anchored to completed-bar data and subsequently revalidated against the live broker quote. The deterministic proposal builder is responsible for executable-side pricing, broker point value, contract size, lot normalization, stop validity and timeframe-capped target selection. ExecutionEngine and RiskEngine remain responsible for account verification, broker permissions, duplicate protection, spread, slippage, margin, total exposure, configured position-count limits and other final gates.

No strategy may:
- Remove or widen a broker-side stop without the existing deterministic execution rules.
- Override daily-loss, equity drawdown, exposure, position-count or emergency shutdown limits.
- Trade a non-XAUUSD instrument.
- Reuse a stale signal after data failure or Groq cooldown.
- Treat model confidence as a statistically calibrated probability of winning.
- Convert an ARMED state into an order.

## Autonomous demo execution

In the current deterministic MT5 demo profile, fresh TRIGGERED candidates are proposed and executed without a Groq call. The candidate evidence includes strategy ID, timeframe, direction, source-bar time, reference levels and rationale. ARMED states remain watches and are never orders. Candidates must be fresh, match their catalogue timeframe, have strategy-specific data readiness and remain within one reference R of the live quote.

Every proposal is still subject to the deterministic execution and risk pipeline. The proposal builder requires a USD account, a tradeable XAUUSD contract, fresh quote, valid structural stop, a strategy reference target that meets the configured minimum 1.5R reward/risk, and a lot size that does not exceed the configured per-trade risk budget. The builder preserves nearer strategy targets and caps distant targets by timeframe (M5 1.5R, M15 1.75R, H1 2.0R, H4 2.5R by default); it never extends a nearer strategy target to force a larger R multiple. Existing BULLIONYX Strategy Brain positions with legacy farther targets are tightened to the applicable timeframe cap during position management; an already-crossed recalibrated target is closed at the current broker quote. Near-target reversal capture then records a best favorable price and closes the strategy-managed position after a configurable reversal, provided it remains profitable. These exit rules do not modify manually opened or untracked positions. ExecutionEngine performs the final broker, synchronization, exposure, spread, slippage, news, margin, duplicate and demo-only checks. Groq availability is not required for this entry path, although it may affect the chat and other AI-assisted functions.

The radar reports a distinct `BLOCKED_SPREAD` state for the spread-sensitive M5/M15 rules when the current bid/ask spread exceeds the configured radar ceiling. Such a rule is not reported as an ordinary NO_SETUP while its entry logic is gated by spread. The dashboard exposes the retained evaluation history at `GET /api/v1/strategy/radar/history?limit=100`. The isolated MT5 broker rebuilds its supervised client after a stale quote or lost RPC worker and retries once. If the quote is still frozen, it can restart the manager-owned local RPyC service while preserving an already-running MT5 terminal. As a final recovery tier, it restarts the MT5 terminal and bridge together only when MT5 itself reports `terminal_info.connected=false` and the project manager confirms ownership of at least one process; externally managed MT5 processes are left untouched. Repeated failures are rate-limited with bounded backoff; stale quotes remain blocked from new entries and exit decisions.

S04 emits a trigger only when its 20/50/190 EMA alignment is newly established. S26 separately detects later completed pullback/rejection entries while that alignment remains established; it allows a preceding H1 close to dip below EMA20 provided it remains above EMA50 (and vice versa for bearish alignment). Neither rule creates an entry on every H1 close.

The autonomous MT5 demo profile sets both `max_simultaneous_positions` and `max_positions_per_symbol` to `0`, which means no position-count ceiling. The radar processes every fresh, distinct TRIGGERED candidate in the current scan, refreshing broker positions, pending orders, quote and account data before each submission. Other profiles can still set positive finite count limits; in those profiles, triggers wait and retry while their completed-bar source remains fresh. The dashboard reports `null` for an unlimited count and exposes `position_count_limits=unlimited`.

Unlimited position count does not mean unlimited exposure. Each proposed order still has to fit the current balance-based per-trade risk budget, live free-margin allocation (at most 80% of available free margin), broker minimum/maximum/step, mandatory structural stop, spread/slippage, synchronization, news and demo-only checks. A 0.10-lot preferred minimum is used only when those live constraints support it; the volume may be lower when the current balance or margin cannot support 0.10. The count limit is not an aggregate stop-risk limit: multiple independently valid positions can add their per-trade risks together.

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
