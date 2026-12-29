# S27 — Expert Wager Daily Fibonacci Continuation

## Status

S27 is registered as `shadow_only`. It is evaluated by the Strategy Brain and tracked by quote-side shadow outcomes, but the autonomous execution gate accepts only catalogue entries whose status is `active`. S27 cannot submit broker orders in this implementation.

## Current rule sequence

1. Require at least 244 completed D1 bars. Use the shift-1, close-based, 240-period linear weighted moving average.
2. Confirm the D1 trend with a three-candle sequence: a close beyond the previous D1 high/low and across the LWMA, a counter-direction stop-hunt candle that remains on the trend side of the LWMA, then a continuation candle.
3. Anchor one Fibonacci cycle to the breakout candle and the nearest previously confirmed D1 two-left/two-right swing.
4. Wait until the D1 confirmation candle has closed before processing M15 bars.
5. Wait for a 0.75 rejection. A visible directional wick is accepted, or an opposite-direction close within the following two M15 bars.
6. Wait for a new confirmed two-left/two-right continuation swing, then its close breakout and a retest/hold in the following one or two M15 bars.
7. The entry is a shadow fill at the confirming M15 close. The stop is the nearest confirmed opposing M15 swing, falling back to the extreme of the post-rejection sequence when no pivot is available. A D1 close through the cycle's origin swing invalidates the cycle.

## Fibonacci mapping used by this implementation

- BUY: 0.0 is the breakout candle high; 100.0 is the originating D1 swing low.
- SELL: 0.0 is the breakout candle low; 100.0 is the originating D1 swing high.
- 0.75 is calculated 75% of the way from the breakout extreme toward the originating swing.
- 1.75 is projected 75% of the impulse span beyond the breakout extreme.

This orientation is encoded in the shadow engine as the working chart interpretation. It must be checked against the guide's example charts before any order-execution promotion. The separate daily-extension limit path currently arms after a later D1 close beyond the 0.0 breakout extreme; it places a shadow limit at 0.75, uses a 100-broker-point stop, and targets 1.75.

## Shadow position management

The shadow outcome tracker models two independent legs:

- Leg 1: volume weight 1.0, structural stop, target at 75% of the entry-to-final-target distance.
- Leg 2: volume weight 2.0, 100 broker points from entry as its stop, target at the final target level.

Each leg is monitored separately. Combined P&L in R is volume-weighted by each leg's initial price risk. MFE and MAE are also aggregated on a volume-weighted risk basis. These figures are simulated price-space metrics, not broker P&L; spread is represented by bid/ask shadow entry and exit, while commission, swap, slippage and outages are not modelled.

## Not yet promoted / remaining guide items

- S27 does not submit live or demo orders. Its 75/25 legs are shadow-only and do not place real split orders.
- The guide's additional post-profit swing-break re-entry is not yet modeled as a second trade in the same cycle.
- Fib relocation and every alternative post-TP / post-SL continuation branch are not yet modeled as separate lifecycle states. A fresh qualifying D1 three-candle breakout can start a new cycle after the prior one is consumed.
- The guide's precious-metal aggregate-lot formula is not applied to account sizing. Existing dynamic risk, margin and broker-volume calculations remain unchanged.

## Tests

Added focused tests cover the LWMA calculation, D1 three-candle confirmation, custom Fibonacci levels, M15 rejection/swing/break/retest, the extension-limit route, cycle invalidation, JSON-persisted state recovery, shadow-only execution eligibility, and independent 75/25 outcome tracking.

Run locally:

```bash
python -m compileall -q gie/trading/strategy_s27_expert_wager.py gie/trading/strategy_brain.py gie/trading/strategy_outcomes.py gie/trading/runner.py
pytest -q tests/test_strategy_s27.py tests/test_strategy_brain.py tests/test_strategy_outcomes.py
pytest -q
```
