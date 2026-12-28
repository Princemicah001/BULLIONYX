from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import gie.trading.strategy_backtest as replay


def _bar(stamp, open_price=100.0, high=100.2, low=99.8, close=100.0, volume=100.0):
    return SimpleNamespace(
        timestamp=stamp,
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def test_strategy_replay_uses_next_m1_bar_and_stop_first(monkeypatch):
    start = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    m1 = [
        _bar(start + timedelta(minutes=i), high=100.2, low=99.8)
        for i in range(7)
    ]
    # The signal is detected at the close of the 10:04 M1 bar (10:05 UTC).
    # It is filled at the open of the next M1 candle, not retroactively.
    m1[5] = _bar(start + timedelta(minutes=5), open_price=100.0, high=102.5, low=99.0, close=101.0)
    triggered = {
        "strategy_id": "S06",
        "event_key": "S06|BUY|M5|one",
        "transition": "IDLE->TRIGGERED",
        "direction": "buy",
        "timeframe": "M5",
        "source_bar_at": start.isoformat(),
        "reference_entry": 100.0,
        "reference_stop": 99.0,
        "reference_target": 102.0,
    }
    calls = {"count": 0}

    def fake_scan(*args, **kwargs):
        calls["count"] += 1
        return {
            "transitions": [triggered] if calls["count"] == 1 else [],
            "strategy_states": {},
        }

    monkeypatch.setattr(replay, "scan_strategy_brain", fake_scan)
    result = replay.run_strategy_brain_backtest(
        {"M1": m1},
        initial_equity=1000.0,
        spread_points=10.0,
        point=0.01,
        slippage_points=1.0,
        contract_size=100.0,
        commission_per_lot=0.0,
    )
    s06 = next(row for row in result["strategies"] if row["strategy_id"] == "S06")
    assert s06["signals"] == 1
    assert s06["closed_trades"] == 1
    trade = s06["trades"][0]
    assert trade["entry_at"] == (start + timedelta(minutes=5)).isoformat()
    assert trade["exit_reason"] == "stop_loss"
    assert trade["pnl_r"] < 0
    assert result["orders_submitted"] is False


def test_strategy_replay_reports_minimum_lot_rejection(monkeypatch):
    start = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    m1 = [_bar(start + timedelta(minutes=i)) for i in range(8)]
    triggered = {
        "strategy_id": "S06",
        "event_key": "S06|BUY|M5|wide-stop",
        "transition": "IDLE->TRIGGERED",
        "direction": "buy",
        "timeframe": "M5",
        "source_bar_at": start.isoformat(),
        "reference_entry": 100.0,
        "reference_stop": 90.0,
        "reference_target": 120.0,
    }
    calls = {"count": 0}

    def fake_scan(*args, **kwargs):
        calls["count"] += 1
        return {"transitions": [triggered] if calls["count"] == 1 else []}

    monkeypatch.setattr(replay, "scan_strategy_brain", fake_scan)
    result = replay.run_strategy_brain_backtest({"M1": m1}, initial_equity=1000.0)
    s06 = next(row for row in result["strategies"] if row["strategy_id"] == "S06")
    assert s06["signals"] == 1
    assert s06["minimum_lot_rejections"] == 1
    assert s06["closed_trades"] == 0


def test_strategy_replay_requires_m1_execution_history():
    try:
        replay.run_strategy_brain_backtest({"M5": []})
    except ValueError as exc:
        assert "M1 candles" in str(exc)
    else:
        raise AssertionError("Expected M1 history validation to fail")



def test_buy_exit_uses_bid_ohlc_without_subtracting_spread_twice(monkeypatch):
    start = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    m1 = [_bar(start + timedelta(minutes=i)) for i in range(7)]
    # BUY entry pays ask (100.10 + slippage). The bid high of 101.15
    # reaches the re-anchored 101.11 TP. A second spread deduction would miss it.
    m1[5] = _bar(
        start + timedelta(minutes=5),
        open_price=100.0,
        high=101.15,
        low=100.0,
        close=101.0,
    )
    candidate = {
        "strategy_id": "S06",
        "event_key": "S06|BUY|M5|bid-side",
        "transition": "IDLE->TRIGGERED",
        "direction": "buy",
        "timeframe": "M5",
        "source_bar_at": start.isoformat(),
        "reference_entry": 100.0,
        "reference_stop": 99.0,
        "reference_target": 101.0,
    }
    calls = {"count": 0}

    def fake_scan(*args, **kwargs):
        calls["count"] += 1
        return {"transitions": [candidate] if calls["count"] == 1 else []}

    monkeypatch.setattr(replay, "scan_strategy_brain", fake_scan)
    result = replay.run_strategy_brain_backtest(
        {"M1": m1},
        initial_equity=1000.0,
        spread_points=10.0,
        point=0.01,
        slippage_points=0.0,
        commission_per_lot=0.0,
    )
    s06 = next(row for row in result["strategies"] if row["strategy_id"] == "S06")
    assert s06["closed_trades"] == 1
    assert s06["trades"][0]["exit_reason"] == "take_profit"



def test_strategy_replay_rejects_spread_and_margin_violations(monkeypatch):
    start = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    m1 = [_bar(start + timedelta(minutes=i)) for i in range(8)]
    candidate = {
        "strategy_id": "S06",
        "event_key": "S06|BUY|M5|risk-gates",
        "transition": "IDLE->TRIGGERED",
        "direction": "buy",
        "timeframe": "M5",
        "source_bar_at": start.isoformat(),
        "reference_entry": 100.0,
        "reference_stop": 99.0,
        "reference_target": 102.0,
    }

    def install_one_signal():
        calls = {"count": 0}

        def fake_scan(*args, **kwargs):
            calls["count"] += 1
            return {"transitions": [candidate] if calls["count"] == 1 else []}

        monkeypatch.setattr(replay, "scan_strategy_brain", fake_scan)

    install_one_signal()
    spread_result = replay.run_strategy_brain_backtest(
        {"M1": m1},
        initial_equity=1000.0,
        spread_points=60.0,
        max_spread_points=50.0,
    )
    assert spread_result["summary"]["spread_rejections"] == 1
    assert spread_result["summary"]["closed_trades_across_isolated_tests"] == 0

    install_one_signal()
    margin_result = replay.run_strategy_brain_backtest(
        {"M1": m1},
        initial_equity=1000.0,
        spread_points=10.0,
        max_spread_points=50.0,
        leverage=1.0,
        max_total_exposure_pct=10.0,
    )
    assert margin_result["summary"]["exposure_rejections"] == 1
    assert margin_result["summary"]["closed_trades_across_isolated_tests"] == 0



def test_replay_warms_indicators_but_ignores_signals_before_evaluation_window(monkeypatch):
    start = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    m1 = [_bar(start + timedelta(minutes=i)) for i in range(12)]
    candidate = {
        "strategy_id": "S06",
        "event_key": "S06|BUY|M5|before-window",
        "transition": "IDLE->TRIGGERED",
        "direction": "buy",
        "timeframe": "M5",
        "source_bar_at": start.isoformat(),
        "reference_entry": 100.0,
        "reference_stop": 99.0,
        "reference_target": 102.0,
    }
    calls = {"count": 0}

    def fake_scan(*args, **kwargs):
        calls["count"] += 1
        return {"transitions": [candidate] if calls["count"] == 1 else []}

    monkeypatch.setattr(replay, "scan_strategy_brain", fake_scan)
    result = replay.run_strategy_brain_backtest(
        {"M1": m1},
        evaluation_start=start + timedelta(minutes=6),
        evaluation_end=start + timedelta(minutes=11),
        spread_points=10.0,
        commission_per_lot=0.0,
    )
    s06 = next(row for row in result["strategies"] if row["strategy_id"] == "S06")
    assert calls["count"] >= 2  # Earlier bars still warm the scanner state.
    assert s06["signals"] == 0
    assert s06["closed_trades"] == 0
    assert result["methodology"]["evaluation_window"]["start_inclusive"].startswith(
        "2026-12-27T10:06:00"
    )
