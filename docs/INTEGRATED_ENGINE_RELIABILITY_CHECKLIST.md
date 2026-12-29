# Integrated Engine Reliability and Trade-Management Checklist

Branch: `fix/integrated-engine-reliability-20261229`

## Implemented in this branch

- [x] Preserve XAUUSD-only routing and existing demo/live safety gates.
- [x] Add typed `BrokerOrderNotExecuted` for adapter-confirmed no-send / confirmed rejection outcomes.
- [x] Preserve uncertain-outcome handling for ambiguous MT5 submissions; do not blindly replay them.
- [x] Calculate adverse slippage directionally. Favourable price improvement is not treated as adverse slippage.
- [x] Keep the configured adverse-slippage threshold; do not raise it to force fills.
- [x] Retry eligible completed-bar radar events after confirmed no-fill market rejections using a fresh quote and fresh proposal, after a bounded 10-second delay and only while the original signal remains fresh.
- [x] Keep history-sync retry separate from market repricing and preserve event de-duplication.
- [x] Fix the AI operational-status endpoint's reference to the removed fixed maximum-lot setting.
- [x] Add regression tests for directional slippage, MT5 no-send classification, AI status and fresh-quote radar retry.
- [x] Retain S27 Expert Wager Daily Fibonacci Continuation on the same branch, including shadow-only lifecycle, guide-specific signal logic and shadow outcome tests.
- [x] Record BULLIONYX trailing/break-even stop changes with timestamp, prior/new stop, market price, entry, initial risk and actor.
- [x] Record close actor/reason/price/volume events in the trade metadata for BULLIONYX-issued closes.

## Still requiring verification or further implementation

- [ ] Run compileall and the focused test suites on the user's Linux/MT5 environment.
- [ ] Run the full pytest suite and resolve any regressions.
- [ ] Confirm the exact 6:11 PM MT5 agent exception from the complete log. Do not infer a fill/no-fill from the truncated UI message.
- [ ] Verify reconciliation against actual MT5 deal history for the affected position IDs; classify legacy MockBroker tickets separately from MT5-linked positions without deleting journal records or inventing P&L.
- [ ] Add explicit dashboard/manual broker modification events. MT5 terminal/mobile SL/TP edits made outside BULLIONYX cannot be attributed reliably from the current journal alone; reconcile deal/order reason and poll current SL/TP snapshots.
- [ ] Add a durable performance view separating total account realized P&L, autonomous unmodified trades, manually modified/closed trades, engine-managed exits, open floating P&L, commissions, swaps and fees.
- [ ] Validate original SL, current SL, stop modification history, initial risk and realized broker P&L per position.
- [ ] Add tests for partial closes, manual MT5 terminal closures, external SL/TP modifications, partial fills and uncertain order submission reconciliation.
- [ ] Validate S27's remaining guide lifecycle/re-entry/relocation rules before any demo execution promotion. S27 remains shadow-only.

## Safety invariants

- No live trading enablement.
- No removal of risk, margin, spread, stop-loss or slippage protections.
- No automatic retry after an ambiguous broker submission.
- No hardcoded lot-size target; size remains derived from current account and broker constraints.
- No fabricated close price or P&L when broker history is absent.
- No push to `main` and no pull request created as part of this work.

## Local verification commands

```bash
cd ~/bullionyx
git fetch origin
git switch --track -c fix/integrated-engine-reliability-20261229 origin/fix/integrated-engine-reliability-20261229
source .venv/bin/activate

python -m compileall -q gie/trading

pytest -q \
  tests/test_mt5_bridge_contract.py \
  tests/test_ai_chat_routes.py \
  tests/test_strategy_radar_execution.py \
  tests/test_strategy_s27.py \
  tests/test_strategy_brain.py \
  tests/test_strategy_outcomes.py

pytest -q
```

Do not restart the currently running engine until the branch passes the local verification above and the current MT5 position state has been reconciled.
