from datetime import datetime, timedelta, timezone
import json

import pytest

from gie.trading import strategy_brain
from gie.trading.strategy_s27_expert_wager import (
    evaluate_s27,
    linear_weighted_moving_average,
)


def _daily_breakout():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bars = []
    for index in range(241):
        low = 2990.0 if index == 238 else 2998.0
        bars.append({
            "time": start + timedelta(days=index),
            "open": 3000.0,
            "high": 3002.0,
            "low": low,
            "close": 3000.0,
            "volume": 100.0,
        })
    breakout_at = start + timedelta(days=241)
    bars.extend([
        {
            "time": breakout_at,
            "open": 3000.0,
            "high": 3013.0,
            "low": 2999.0,
            "close": 3010.0,
            "volume": 150.0,
        },
        {
            "time": breakout_at + timedelta(days=1),
            "open": 3010.0,
            "high": 3012.0,
            "low": 3003.0,
            "close": 3006.0,
            "volume": 130.0,
        },
        {
            "time": breakout_at + timedelta(days=2),
            "open": 3006.0,
            "high": 3015.0,
            "low": 3005.0,
            "close": 3013.0,
            "volume": 140.0,
        },
    ])
    return bars


def _m15_bar(stamp, open_price, high, low, close):
    return {
        "time": stamp,
        "open": float(open_price),
        "high": float(high),
        "low": float(low),
        "close": float(close),
        "volume": 100.0,
    }


def _rejection_sequence(now):
    start = now - timedelta(minutes=105)
    return [
        _m15_bar(start, 2996.0, 2998.0, 2993.0, 2997.0),
        _m15_bar(start + timedelta(minutes=15), 2997.0, 2999.0, 2996.0, 2998.0),
        _m15_bar(start + timedelta(minutes=30), 3000.0, 3003.0, 2997.0, 3002.0),
        _m15_bar(start + timedelta(minutes=45), 2999.0, 3000.0, 2996.0, 2998.0),
        _m15_bar(start + timedelta(minutes=60), 2998.0, 2999.0, 2995.0, 2997.0),
        _m15_bar(start + timedelta(minutes=75), 3001.0, 3005.0, 3000.0, 3004.0),
        _m15_bar(start + timedelta(minutes=90), 3002.0, 3004.0, 3001.5, 3003.5),
    ]


def test_lwma240_uses_higher_weight_for_the_latest_completed_close():
    values = [float(value) for value in range(1, 241)]
    assert linear_weighted_moving_average(values, 240) == pytest.approx(481.0 / 3.0)
    assert linear_weighted_moving_average(values[:-1], 240) is None


def test_daily_breakout_arms_custom_fibonacci_cycle():
    daily = _daily_breakout()
    now = daily[-1]["time"] + timedelta(days=1, hours=3)

    candidate = evaluate_s27(daily, [], None, now=now, point_size=0.01)

    assert candidate is not None
    assert candidate["strategy_id"] == "S27"
    assert candidate["state"] == "ARMED"
    assert candidate["shadow_only"] is True
    assert candidate["execution_eligible"] is False
    fib = candidate["fibonacci"]
    assert fib["0.0"] == pytest.approx(3013.0)
    assert fib["100.0"] == pytest.approx(2990.0)
    assert fib["0.75"] == pytest.approx(2995.75)
    assert fib["1.75"] == pytest.approx(3030.25)
    assert candidate["lifecycle"]["trend_confirmation"]["lwma_period"] == 240
    assert candidate["lifecycle"]["trend_confirmation"]["directional_sequence_confirmed"] is True


def test_rejection_swing_break_and_stop_hunt_emit_two_leg_shadow_candidate():
    daily = _daily_breakout()
    now = daily[-1]["time"] + timedelta(days=1, hours=3)
    armed = evaluate_s27(daily, [], None, now=now, point_size=0.01)

    triggered = evaluate_s27(
        daily,
        _rejection_sequence(now),
        armed,
        now=now,
        point_size=0.01,
    )

    assert triggered is not None
    assert triggered["state"] == "TRIGGERED"
    assert triggered["entry_mode"] == "fib_075_rejection_confirmed_swing_break"
    assert triggered["reference_entry"] == pytest.approx(3003.5)
    assert triggered["reference_stop"] < triggered["reference_entry"]
    assert triggered["reference_target"] == pytest.approx(3013.0)
    assert triggered["reference_risk_reward"] > 0
    legs = triggered["shadow_target_legs"]
    assert len(legs) == 2
    assert legs[0]["volume_weight"] == 1.0
    assert legs[1]["volume_weight"] == 2.0
    assert legs[0]["take_profit"] == pytest.approx(
        triggered["reference_entry"]
        + 0.75 * (triggered["reference_target"] - triggered["reference_entry"])
    )
    assert legs[1]["stop_loss"] == pytest.approx(
        triggered["reference_entry"] - 1.0
    )
    assert triggered["execution_eligible"] is False


def test_filled_s27_cycle_cannot_reenter_the_same_fibonacci_level():
    daily = _daily_breakout()
    now = daily[-1]["time"] + timedelta(days=1, hours=3)
    armed = evaluate_s27(daily, [], None, now=now, point_size=0.01)
    triggered = evaluate_s27(
        daily, _rejection_sequence(now), armed, now=now, point_size=0.01
    )

    next_scan = evaluate_s27(
        daily,
        _rejection_sequence(now) + [
            _m15_bar(now, 3003.0, 3010.0, 3002.0, 3009.0)
        ],
        triggered,
        now=now + timedelta(minutes=15),
        point_size=0.01,
    )

    assert next_scan is not None
    assert next_scan["state"] == "ARMED"
    assert next_scan["lifecycle"]["phase"] == "COMPLETE"
    assert next_scan["lifecycle"]["used"] is True


def test_later_daily_close_beyond_zero_arms_limit_at_point_075():
    daily = _daily_breakout()
    now = daily[-1]["time"] + timedelta(days=1, hours=3)
    armed = evaluate_s27(daily, [], None, now=now, point_size=0.01)
    next_daily = daily[-1]["time"] + timedelta(days=1)
    extension_day = {
        "time": next_daily,
        "open": 3010.0,
        "high": 3017.0,
        "low": 3008.0,
        "close": 3015.0,
        "volume": 120.0,
    }
    extended_daily = daily + [extension_day]
    armed_limit = evaluate_s27(
        extended_daily, [], armed,
        now=next_daily + timedelta(days=1, hours=1),
        point_size=0.01,
    )

    assert armed_limit is not None
    assert armed_limit["state"] == "ARMED"
    assert armed_limit["lifecycle"]["phase"] == "WAIT_LIMIT_FILL"

    limit_time = next_daily + timedelta(days=1, minutes=15)
    limit_bars = [
        _m15_bar(limit_time, 3010.0, 3012.0, 3008.0, 3010.0),
        _m15_bar(limit_time + timedelta(minutes=15), 3000.0, 3002.0, 2994.0, 2997.0),
    ]
    filled = evaluate_s27(
        extended_daily, limit_bars, armed_limit,
        now=limit_time + timedelta(minutes=30),
        point_size=0.01,
    )

    assert filled is not None
    assert filled["state"] == "TRIGGERED"
    assert filled["entry_mode"] == "daily_close_100_limit_at_075"
    assert filled["reference_entry"] == pytest.approx(2995.75)
    assert filled["reference_stop"] == pytest.approx(2994.75)
    assert filled["reference_target"] == pytest.approx(3030.25)


def test_strategy_brain_reports_s27_as_shadow_only_not_executable():
    daily = _daily_breakout()
    now = daily[-1]["time"] + timedelta(days=1, hours=3)
    result = strategy_brain.scan_strategy_brain(
        {"D1": daily, "M15": _rejection_sequence(now)},
        now=now,
        point_size=0.01,
    )

    candidate = next(
        item for item in result["candidates"]
        if item["strategy_id"] == "S27"
    )
    evaluation = result["strategy_evaluations"]["S27"]

    assert candidate["state"] == "TRIGGERED"
    assert candidate["execution_eligible"] is False
    assert evaluation["catalogue_status"] == "shadow_only"
    assert evaluation["state"] == "TRIGGERED"
    assert evaluation["data_ready"] is True
    assert evaluation["execution_eligible"] is False


def test_completed_daily_close_beyond_origin_swing_invalidates_cycle():
    daily = _daily_breakout()
    now = daily[-1]["time"] + timedelta(days=1, hours=3)
    armed = evaluate_s27(daily, [], None, now=now, point_size=0.01)
    invalidation_day = {
        "time": daily[-1]["time"] + timedelta(days=1),
        "open": 2995.0,
        "high": 2998.0,
        "low": 2985.0,
        "close": 2988.0,
        "volume": 150.0,
    }

    invalidated = evaluate_s27(
        daily + [invalidation_day],
        [],
        armed,
        now=invalidation_day["time"] + timedelta(days=1, hours=1),
        point_size=0.01,
    )

    assert invalidated is not None
    assert invalidated["state"] == "INVALIDATED"
    assert invalidated["lifecycle"]["phase"] == "INVALIDATED"
    assert invalidated["lifecycle"]["used"] is True


def test_s27_swing_sequence_survives_json_state_round_trip():
    daily = _daily_breakout()
    now = daily[-1]["time"] + timedelta(days=1, hours=3)
    armed = evaluate_s27(daily, [], None, now=now, point_size=0.01)
    all_bars = _rejection_sequence(now)

    partial = evaluate_s27(
        daily, all_bars[:4], armed, now=now, point_size=0.01
    )
    persisted = json.loads(json.dumps(partial, default=str))

    resumed = evaluate_s27(
        daily,
        all_bars,
        persisted,
        now=now + timedelta(minutes=15),
        point_size=0.01,
    )

    assert resumed is not None
    assert resumed["state"] == "TRIGGERED"
    assert resumed["entry_mode"] == "fib_075_rejection_confirmed_swing_break"
