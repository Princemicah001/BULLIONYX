# BULLIONYX Strategy Performance and Attribution

## Purpose

This subsystem makes Strategy Brain evidence measurable using closed XAUUSD trades already stored in the trade journal. It enriches analyst context and exposes a read-only dashboard API.

## Attribution semantics

A trade may contain one or more recent Strategy Brain candidate IDs in the evidence sent to the analyst. On execution, these IDs are stored as strategy_context_ids in the trade record.

When the trade closes, its net P/L is split equally across the context IDs. This prevents multiple candidate IDs from multiplying aggregate P/L.

This is **context co-occurrence attribution, not causal attribution**. The AI may have selected a trade for reasons beyond a particular candidate, and the candidate may not have been the decisive cause. The dashboard and analyst must label these outcomes accordingly.

Only closed XAUUSD records with finite P/L and at least one recognised S01-S25 identifier are included. Open trades, unrelated symbols and records without strategy evidence are excluded.

## Metrics

For each catalogue entry, the subsystem reports closed context-linked trade count, wins/losses, win rate, allocated net P/L, profit factor, average realised R multiple, sample sufficiency and an evidence state.

The default minimum sample is 30 closed context-linked trades. Before that threshold, the ranking score stays neutral. Once the threshold is met, observed expectancy and profit factor may influence candidate ordering. The score is a ranking aid, not a win probability, and it does not authorise or veto orders.

No strategy is automatically promoted to execution based on this first attribution layer. Proper promotion still requires independent candidate-outcome tracking, historical out-of-sample testing, walk-forward validation and demo forward testing.

## Integration

- Execution records preserve strategy-context IDs extracted from proposal evidence.
- Decision analysis appends performance context for fresh Strategy Brain candidates.
- GET /api/v1/strategy-performance returns all catalogue entries and their current attribution summary.
- The deterministic risk and execution engines remain authoritative.


## Independent shadow-candidate outcomes

The runner now records each fresh TRIGGERED candidate as an independent virtual position at the first fresh executable-side quote observed after the completed-bar signal. BUY entries use ask and exits use bid; SELL entries use bid and exits use ask. A candidate is closed by its reference stop, target or expiry, and records its realised R, maximum favourable excursion (MFE) and maximum adverse excursion (MAE).

The shadow ledger is persisted in journal state and bounded to a maximum of 500 open candidates and 5,000 closed outcomes. Repeated event keys are deduplicated. Stale quotes neither register new shadow candidates nor advance existing ones.

The selector now uses these independent shadow outcomes for performance-based candidate ordering after the minimum sample threshold. The executed-trade context co-occurrence metrics remain separately visible and are supplied to the analyst as secondary context.

Shadow outcomes are **not actual fills or realised account P/L**. Bid/ask reflects spread, but the simulation does not include commissions, swaps, broker slippage, network outages, order rejection, or exact tick-by-tick paths between runner observations. They are preliminary evidence only; historical out-of-sample and demo forward validation are still required.


## Independent historical strategy replay

A read-only endpoint at GET /api/v1/strategy-backtest replays the deterministic Strategy Brain rules against broker M1/M5/M15/H1/H4/D1 history. Each strategy is simulated in isolation with its own starting equity, 0.25% maximum risk per trade by default, 1% daily-loss cap and 2% maximum drawdown stop.

Signals are detected only after completed bars and are filled no earlier than the next M1 bar. The replay assumes MT5 OHLC is bid data, applies a static spread and adverse slippage, deducts round-turn commission, respects broker minimum lot and lot-step constraints, and assumes stop-first execution when M1 OHLC touches both barriers.

The results are independent strategy research, **not a combined portfolio backtest and not the Groq analyst's final trade decisions**. Static spread cannot represent historical spread changes; M1 OHLC cannot reconstruct exact intrabar price order; swaps, financing, broker outages, requotes and variable latency are not simulated. Results must be followed by out-of-sample validation, walk-forward tests and demo forward testing.


The strategy-backtest endpoint accepts an optional spread_points query parameter. When omitted, it uses the current broker quote spread if fresh; during market closure or stale-quote conditions it falls back to the configured maximum spread as a conservative static assumption. The response identifies the source of the spread assumption.


The replay also rejects entries above the configured global spread ceiling, applies the autonomous 10% margin-exposure ceiling using the broker leverage snapshot, and enforces the broker minimum/maximum lot and lot-step constraints. Each strategy is isolated, so exposure is checked against that strategy's own simulated position rather than a shared multi-strategy portfolio.



## Chronological, out-of-sample and walk-forward validation

The read-only GET /api/v1/strategy-validation endpoint adds three chronological entry windows: 60% in-sample, 20% validation and 20% untouched out-of-sample. Each replay receives earlier completed candles for indicator warm-up, but the completed-bar decision timestamp must fall inside the measured window before a candidate is accepted. A trade entered inside a window may use later candles to resolve its stop, target or expiry; attribution is by entry window.

The report also adds rolling fixed-rule test windows. These are not parameter-optimisation folds: the catalogue rules are not fitted or selected on the preceding window. The endpoint reports per-strategy trade count, expectancy in R, profit factor, net P/L, win rate and drawdown for each chronological partition and rolling test fold.

The Monte Carlo section bootstraps the untouched OOS trade R-multiples with replacement and reports return percentiles, probability of a negative terminal return and frequency of breaching the configured drawdown threshold. This tests sensitivity to trade ordering only. It does not add new market observations, model strategy correlation, regime shifts, changing volatility, news gaps, swaps or execution outages.

The default minimum OOS sample is 30 closed trades. Positive statistics below that threshold are labelled insufficient. Even when a strategy meets the threshold and reports positive research evidence, it is never automatically promoted or enabled for execution. Full local test execution, independent review and demo forward validation remain mandatory.
