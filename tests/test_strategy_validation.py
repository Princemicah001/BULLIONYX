from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import gie.trading.strategy_validation as validation


def _history(hours=60):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return {
        "M1": [
            SimpleNamespace(
                timestamp=start + timedelta(minutes=index),
                open=2600.0,
                high=2600.5,
                low=2599.5,
                close=2600.1,
                volume=100.0,
            )
            for index in range(hours * 60)
        ]
    }


def test_validation_partitions_are_chronological_and_oos_is_not_promoted(monkeypatch):
    calls = []

    def fake_replay(candles, **kwargs):
        start = kwargs["evaluation_start"]
        end = kwargs["evaluation_end"]
        calls.append((start, end))
        trade = {
            "entry_at": (start + timedelta(minutes=1)).isoformat(),
            "net_pnl_usd": 2.0,
            "pnl_r": 0.2,
        }
        return {
            "strategies": [
                {
                    "strategy_id": "S01",
                    "signals": 1,
                    "trades": [trade],
                }
            ],
            "open_positions_at_end": [],
            "summary": {},
        }

    monkeypatch.setattr(validation, "run_strategy_brain_backtest", fake_replay)
    report = validation.run_strategy_validation(
        _history(),
        min_oos_trades=2,
        monte_carlo_paths=100,
        walk_forward_train_hours=24,
        walk_forward_test_hours=12,
        walk_forward_step_hours=12,
    )

    in_sample = report["partitions"]["in_sample"]["window"]
    holdout = report["partitions"]["validation"]["window"]
    oos = report["partitions"]["out_of_sample"]["window"]
    assert in_sample["end_exclusive"] == holdout["start_inclusive"]
    assert holdout["end_exclusive"] == oos["start_inclusive"]
    assert len(calls) == 6  # Three partitions plus three chronological test folds.

    s01 = next(row for row in report["strategies"] if row["strategy_id"] == "S01")
    assert s01["out_of_sample"]["closed_trades"] == 1
    assert s01["evidence_state"] == "insufficient_oos_sample"
    assert s01["promotion_eligible"] is False
    assert s01["walk_forward"]["fold_count"] == 3
    assert s01["monte_carlo"]["paths"] == 100
    assert report["orders_submitted"] is False
    assert report["promotion_performed"] is False


def test_monte_carlo_sequence_stress_is_reproducible():
    trades = [
        {"pnl_r": 1.5},
        {"pnl_r": -1.0},
        {"pnl_r": 0.4},
        {"pnl_r": -0.7},
    ]
    first = validation.monte_carlo_trade_sequence(
        trades, paths=250, risk_per_trade_pct=0.25, seed=12345
    )
    second = validation.monte_carlo_trade_sequence(
        trades, paths=250, risk_per_trade_pct=0.25, seed=12345
    )
    assert first == second
    assert first["state"] == "bootstrap_sequence_stress_only"
    assert first["sample_trades"] == len(trades)
    assert 0.0 <= first["probability_of_loss_pct"] <= 100.0


def test_validation_rejects_duplicate_m1_timestamps():
    candles = _history(hours=1)
    candles["M1"][1].timestamp = candles["M1"][0].timestamp
    try:
        validation.run_strategy_validation(candles)
    except ValueError as exc:
        assert "duplicate or non-monotonic" in str(exc)
    else:
        raise AssertionError("Expected duplicate M1 timestamps to be rejected")
