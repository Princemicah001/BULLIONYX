# BULLIONYX Autonomous Trading Implementation Status

Updated: 2026-12-27

This document distinguishes completed engineering work from planned work. A merged implementation is not evidence of profitability; all strategy results remain subject to historical, out-of-sample and demo forward validation.

## Delivered in the strategy-intelligence tranche

- Added strategy-context ID extraction and persistence on executed trade journal records.
- Added context-linked closed-trade metrics for the S01-S25 catalogue. Multi-candidate trade P/L is allocated across the linked IDs so aggregate P/L is not multiplied.
- Explicitly labels executed-trade attribution as co-occurrence, not causation.
- Added a persistent quote-side shadow-outcome ledger for individual Strategy Brain signals. Fresh candidates are registered at the first valid broker quote; BUY entries use ask and exits use bid, while SELL entries use bid and exits use ask.
- Shadow candidates close on their reference stop, target or expiry; the ledger stores realised R, MFE and MAE and deduplicates event keys.
- Stale quotes pause shadow tracking. The ledger is bounded to 500 open and 5,000 closed candidates.
- Added sample-aware candidate ordering using shadow outcomes. Fewer than 30 closed shadow observations results in a neutral score. Ranking does not create, approve, veto or size an order and is not a win probability.
- Added an isolated historical replay of the deterministic Strategy Brain using completed M5/M15/H1/H4/D1 signals and next-M1-bar execution.
- The replay uses bid-side MT5 OHLC assumptions, static spread, per-side slippage, round-turn commission, broker lot constraints, 0.25% default trade risk, 1% daily loss, 2% drawdown, maximum spread and 10% margin exposure.
- Ambiguous M1 candles touching both stop and target resolve to the stop.
- Added read-only APIs:
  - GET /api/v1/strategy-performance
  - GET /api/v1/strategy-backtest
- Added focused tests for identifier parsing, attribution, sample thresholds, shadow candidate lifecycle, quote-side execution assumptions, stop-first ambiguity, minimum-lot rejection, spread rejection and margin rejection.

## Important limitations of this tranche

- Strategy-context executed-trade attribution is associative. It does not identify which candidate actually caused the AI analyst's decision.
- Shadow outcomes are not actual fills or account P/L. They do not model commission, swap, broker slippage, requotes, outages or every intermediate tick between runner polls.
- The strategy replay tests each rule in an isolated account. It is not a combined portfolio simulation and does not model correlation or cross-strategy capital competition.
- The strategy replay is a baseline historical replay. It does not yet provide strategy-specific chronological train/validation/test reports, rolling walk-forward windows or Monte Carlo resampling.
- The replay does not test Groq's subjective decisions, AI position management, partial exits or the full production execution stack.
- The dashboard APIs are available, but a dedicated visual Strategy Intelligence panel has not yet been integrated into dashboard.html.
- The autonomous runner still uses its existing polling cadence. This tranche does not claim one-second end-to-end market surveillance.
- Existing break-even/trailing and AI position-review features remain in place; partial profit-taking and structural trailing are not added here.
- Crash-safe automatic runner recovery is not added. The existing service-restart behaviour remains: the in-process runner stops on a dashboard service restart.
- The data-dependent and context-only catalogue entries remain unpromoted. Their missing source data and validation requirements are unchanged.

## Required next phases

### A. Run and repair the new validation suite

Run locally in the project virtual environment:
- compileall for gie, scripts and tests
- the focused strategy-performance, strategy-outcome and strategy-backtest tests
- the complete pytest suite
- verify both APIs with a read-only demo connection

Do not use CI to bypass local validation. No test result should be reported as passing until it has actually run.

### B. Build strategy-specific validation reports

- Add chronological in-sample, validation and untouched out-of-sample partitions.
- Add rolling walk-forward windows for each eligible rule.
- Add Monte Carlo trade-sequence stress tests.
- Use point-in-time data for macro and event strategies.
- Include realistic variable spreads where historical broker data permits.
- Require minimum sample size and positive net expectancy after all available costs before any strategy can be promoted.

### C. Build the combined portfolio allocator

- Estimate strategy return correlation and shared risk.
- Select opportunities across independent strategies without stacking duplicate exposure.
- Enforce one shared account-level position, margin and drawdown budget.
- Keep strategy preference separate from execution approval.
- Test the allocator as a combined portfolio, not as a sum of isolated strategy curves.

### D. Extend position management

- Add tested partial profit-taking.
- Add structural trailing and volatility-aware exit comparison.
- Reconcile every broker modification.
- Run simulated tests for outages, requotes, gaps and partial fills.

### E. Complete unattended operations and UI

- Add explicitly opted-in, fail-closed crash recovery only after broker-history reconciliation and ownership checks.
- Keep broker-side SL/TP protection as the independent safety layer.
- Add the visual Strategy Intelligence panel with catalogue status, shadow outcomes, actual execution context, data coverage and clear evidence labels.
- Add operational alerts for stale quotes, missing candles, runner errors, database failures and provider quota exhaustion.

### F. Demo forward validation

- Verify the exact MT5 demo contract size, tick value, tick size, minimum lot and lot step.
- Test on the $1,000 demo account under conservative limits.
- Compare predicted and actual fills, costs, outcomes, slippage and drawdown.
- Do not enable live trading or increase risk based on a short profitable period.

## Promotion rule

No strategy or allocator is considered production-ready because it has a persuasive name, a high backtest return, a few winning shadow signals or an attractive three-day demo result. Promotion requires reproducible, net-of-cost out-of-sample evidence, walk-forward stability, controlled demo forward testing and explicit owner approval.
