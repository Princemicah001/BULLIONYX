from datetime import datetime, timedelta, timezone

from gie.trading import candle_intelligence as ci
from gie.trading.strategy_outcomes import ACTIVE_IDS


def _bar(stamp, open_price=3000.0, high=3002.0, low=2998.0, close=3001.0, volume=100.0):
    return {
        "timestamp": stamp,
        "open": open_price,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


def test_candle_catalogue_has_timeframe_specific_executable_rules():
    assert len(ci.CANDLE_STRATEGY_CATALOG) == 12
    assert "CB01_PIN_BAR_M5" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB02_ENGULFING_H1" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB03_INSIDE_FALSE_BREAK_M15" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB04_INSIDE_BREAKOUT_H1" in ci.CANDLE_STRATEGY_CATALOG
    assert set(ci.CANDLE_STRATEGY_CATALOG).issubset(ACTIVE_IDS)


def test_bullish_pin_bar_is_detected_from_closed_candle_shape():
    bars = [
        _bar(datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)),
        _bar(datetime(2026, 12, 29, 10, 5, tzinfo=timezone.utc),
             open_price=3001.0, high=3003.0, low=2988.0, close=3002.0),
        _bar(datetime(2026, 12, 29, 10, 10, tzinfo=timezone.utc),
             open_price=3001.0, high=3003.0, low=2988.0, close=3002.0),
    ]
    patterns = ci._patterns(bars, atr=8.0)
    assert any(
        item["name"] == "bullish_pin_bar" and item["direction"] == "bullish"
        for item in patterns
    )


def test_bullish_engulfing_requires_real_body_engulfment():
    bars = [
        _bar(datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)),
        _bar(datetime(2026, 12, 29, 10, 5, tzinfo=timezone.utc),
             open_price=3005.0, high=3006.0, low=3000.0, close=3001.0),
        _bar(datetime(2026, 12, 29, 10, 10, tzinfo=timezone.utc),
             open_price=3000.0, high=3008.0, low=2999.0, close=3007.0),
    ]
    patterns = ci._patterns(bars, atr=5.0)
    assert any(item["name"] == "bullish_engulfing" for item in patterns)


def test_inside_bar_false_break_requires_sweep_and_close_back_inside():
    older = _bar(datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc),
                 open_price=3000.0, high=3010.0, low=2990.0, close=3005.0)
    inside = _bar(datetime(2026, 12, 29, 10, 5, tzinfo=timezone.utc),
                  open_price=3003.0, high=3008.0, low=2992.0, close=3004.0)
    false_break = _bar(datetime(2026, 12, 29, 10, 10, tzinfo=timezone.utc),
                       open_price=2990.0, high=3006.0, low=2988.0, close=3001.0)
    patterns = ci._patterns([older, inside, false_break], atr=6.0)
    assert any(
        item["name"] == "inside_bar_false_break_down"
        and item["direction"] == "bullish"
        for item in patterns
    )


def test_inside_bar_breakout_requires_completed_close_outside_mother_bar():
    mother = _bar(datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc),
                  open_price=3000.0, high=3010.0, low=2990.0, close=3005.0)
    inside = _bar(datetime(2026, 12, 29, 10, 5, tzinfo=timezone.utc),
                   open_price=3003.0, high=3008.0, low=2992.0, close=3004.0)
    breakout = _bar(datetime(2026, 12, 29, 10, 10, tzinfo=timezone.utc),
                    open_price=3007.0, high=3014.0, low=3006.0, close=3012.0)
    patterns = ci._patterns([mother, inside, breakout], atr=6.0)
    signal = next(item for item in patterns if item["family"] == "inside_bar_breakout")
    assert signal["direction"] == "bullish"
    assert signal["mother_low"] == 2990.0
    assert signal["mother_high"] == 3010.0


def test_forming_candle_is_excluded_from_market_context():
    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    completed = [
        _bar(now - timedelta(minutes=5 * (40 - index)))
        for index in range(40)
    ]
    forming = _bar(now - timedelta(minutes=2), open_price=3001.0,
                   high=3005.0, low=2999.0, close=3004.0)
    result = ci._completed_bars(completed + [forming], "M5", now)
    assert len(result) == 40
    assert result[-1]["time"] == now - timedelta(minutes=5)


def test_market_report_contains_top_down_context_without_fake_probability():
    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    candles = {}
    durations = {"M5": 5, "M15": 15, "H1": 60, "H4": 240, "D1": 1440}
    for timeframe, minutes in durations.items():
        bars = []
        for index in range(45):
            stamp = now - timedelta(minutes=minutes * (45 - index))
            close = 3000.0 + index * 0.4
            bars.append(_bar(stamp, open_price=close - 0.1,
                             high=close + 0.6, low=close - 0.6,
                             close=close))
        candles[timeframe] = bars

    report = ci.analyze_candle_market(candles, now=now)
    assert report["symbol"] == "XAUUSD"
    assert set(report["timeframes"]) == {"M5", "M15", "H1", "H4", "D1"}
    assert report["directional_outlook"]["probability"] is None
    assert report["directional_outlook"]["confidence_type"]
    assert report["methodology"] == "trend + key level + completed candle signal"


def test_stale_intraday_series_is_not_used():
    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    latest_stale_bar = now - timedelta(hours=3)
    stale = [
        _bar(latest_stale_bar - timedelta(minutes=5 * (39 - index)))
        for index in range(40)
    ]
    assert stale[-1]["timestamp"] == latest_stale_bar
    assert ci._completed_bars(stale, "M5", now) == []


def test_book_setup_candidate_requires_key_level_and_higher_timeframe_agreement():
    stamp = datetime(2026, 12, 29, 11, 45, tzinfo=timezone.utc)
    entry_context = {
        "status": "ready",
        "regime": "trending",
        "patterns": [{
            "name": "bullish_pin_bar",
            "family": "pin_bar",
            "direction": "bullish",
            "strength": 0.9,
            "description": "Long lower wick rejection.",
        }],
        "atr14": 10.0,
        "last_close": 3000.0,
        "last_completed_at": stamp.isoformat(),
        "location": "support",
        "support": {"price": 2998.0, "touches": 3},
        "resistance": {"price": 3020.0, "touches": 2},
        "trend": "bullish",
        "phase": "retracement",
        "pullback_fraction": 0.4,
        "candle": {"lower_wick": 6.0, "upper_wick": 1.0},
    }
    contexts = {
        "D1": {"status": "ready", "trend": "bullish"},
        "H4": {"status": "ready", "trend": "bullish"},
        "H1": entry_context,
    }
    candidates = ci._candidate_for(entry_context, "H1", contexts)
    assert candidates
    candidate = candidates[0]
    assert candidate["strategy_id"] == "CB01_PIN_BAR_H1"
    assert candidate["data_source"] == "MT5 broker XAUUSD completed OHLC"
    assert candidate["is_order"] is False
    assert candidate["reference_stop"] < candidate["reference_entry"]
    assert candidate["confluence_score"] >= 0.66
