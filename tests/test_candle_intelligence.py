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
    assert len(ci.CANDLE_STRATEGY_CATALOG) == 33
    assert "CB01_PIN_BAR_M5" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB02_ENGULFING_H1" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB03_INSIDE_FALSE_BREAK_M15" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB04_INSIDE_BREAKOUT_H1" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB05_TWEEZER_REVERSAL_H1" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB06_STAR_REVERSAL_M15" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB07_HARAMI_REVERSAL_M5" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB08_RANGE_FALSE_BREAK_H1" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB09_DOJI_CONFIRMATION_H1" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB10_OUTSIDE_BAR_H1" in ci.CANDLE_STRATEGY_CATALOG
    assert "CB11_RANGE_BREAKOUT_M5" in ci.CANDLE_STRATEGY_CATALOG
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



def test_inside_bar_false_breakout_must_close_inside_the_full_mother_range():
    mother = _bar(
        datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc),
        open_price=3000.0, high=3010.0, low=2990.0, close=3005.0,
    )
    inside = _bar(
        datetime(2026, 12, 29, 11, 0, tzinfo=timezone.utc),
        open_price=3003.0, high=3008.0, low=2992.0, close=3004.0,
    )
    # Sweeps below the mother low but closes above the mother high: not a false break.
    outside_close = _bar(
        datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc),
        open_price=2988.0, high=3015.0, low=2985.0, close=3012.0,
    )
    patterns = ci._patterns([mother, inside, outside_close], atr=6.0)
    assert not any(
        item["family"] == "inside_false_break" for item in patterns
    )


def test_tweezer_top_is_recognised_as_a_book_reversal_family():
    stamp = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    bars = [
        _bar(stamp, open_price=3001.0, high=3006.0, low=2998.0, close=3002.0),
        _bar(stamp + timedelta(hours=1), open_price=3000.0, high=3010.0, low=2998.0, close=3008.0),
        _bar(stamp + timedelta(hours=2), open_price=3008.0, high=3010.0, low=2998.0, close=3001.0),
    ]
    patterns = ci._patterns(bars, atr=6.0)
    assert any(
        item["name"] == "tweezer_top"
        and item["family"] == "two_candle_reversal"
        and item["direction"] == "bearish"
        for item in patterns
    )


def test_morning_star_and_harami_are_recognised():
    stamp = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    morning_star = [
        _bar(stamp, open_price=3010.0, high=3012.0, low=2998.0, close=3000.0),
        _bar(stamp + timedelta(hours=1), open_price=3000.0, high=3003.0, low=2998.0, close=3001.0),
        _bar(stamp + timedelta(hours=2), open_price=3001.0, high=3012.0, low=3000.0, close=3011.0),
    ]
    patterns = ci._patterns(morning_star, atr=6.0)
    assert any(
        item["name"] == "morning_star"
        and item["family"] == "three_candle_reversal"
        and item["direction"] == "bullish"
        for item in patterns
    )

    harami = [
        _bar(stamp, open_price=3010.0, high=3012.0, low=2998.0, close=3000.0),
        _bar(stamp + timedelta(hours=1), open_price=3010.0, high=3011.0, low=2999.0, close=3000.0),
        _bar(stamp + timedelta(hours=2), open_price=3004.0, high=3007.0, low=3003.0, close=3006.0),
    ]
    patterns = ci._patterns(harami, atr=6.0)
    assert any(
        item["name"] == "harami"
        and item["family"] == "harami"
        and item["direction"] == "bullish"
        for item in patterns
    )


def test_choppy_support_reversal_is_eligible_and_audited():
    stamp = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    entry_context = {
        "status": "ready", "regime": "choppy", "patterns": [{
            "name": "bullish_pin_bar", "family": "pin_bar", "direction": "bullish",
            "strength": 0.9, "description": "Long lower wick at range support.",
        }],
        "atr14": 10.0, "last_close": 3000.0,
        "last_completed_at": stamp.isoformat(), "location": "support",
        "support": {"price": 2998.0, "touches": 3, "distance_atr": 0.2},
        "resistance": {"price": 3020.0, "touches": 2, "distance_atr": 2.0},
        "trend": "neutral", "phase": "unclear", "pullback_fraction": None,
        "candle": {"lower_wick": 6.0, "upper_wick": 1.0},
    }
    contexts = {
        "D1": {"status": "ready", "trend": "neutral"},
        "H4": {"status": "ready", "trend": "neutral"},
        "H1": entry_context,
    }
    diagnostics = []
    candidates = ci._candidate_for(
        entry_context, "H1", contexts, diagnostics=diagnostics
    )
    assert candidates
    assert candidates[0]["direction"] == "buy"
    assert diagnostics[0]["state"] == "TRIGGERED"
    assert diagnostics[0]["reason_code"] == "ENTRY_RULES_CONFIRMED"


def test_choppy_midrange_pattern_is_rejected_with_explicit_reason():
    stamp = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    entry_context = {
        "status": "ready", "regime": "choppy", "patterns": [{
            "name": "bullish_pin_bar", "family": "pin_bar", "direction": "bullish",
            "strength": 0.9, "description": "Long lower wick away from a boundary.",
        }],
        "atr14": 10.0, "last_close": 3000.0,
        "last_completed_at": stamp.isoformat(), "location": "mid_range",
        "support": {"price": 2980.0, "touches": 2, "distance_atr": 2.0},
        "resistance": {"price": 3020.0, "touches": 2, "distance_atr": 2.0},
        "trend": "neutral", "phase": "unclear", "pullback_fraction": None,
        "candle": {"lower_wick": 6.0, "upper_wick": 1.0},
    }
    contexts = {
        "D1": {"status": "ready", "trend": "neutral"},
        "H4": {"status": "ready", "trend": "neutral"},
        "H1": entry_context,
    }
    diagnostics = []
    assert ci._candidate_for(
        entry_context, "H1", contexts, diagnostics=diagnostics
    ) == []
    assert diagnostics[0]["state"] == "REJECTED"
    assert diagnostics[0]["reason_code"] == "CHOPPY_MID_RANGE"


def test_inside_bar_compression_is_reported_as_armed_not_ordered():
    stamp = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    entry_context = {
        "status": "ready", "regime": "ranging", "patterns": [{
            "name": "inside_bar", "family": "inside_bar", "direction": "neutral",
            "strength": 0.5, "mother_high": 3010.0, "mother_low": 2990.0,
        }],
        "atr14": 10.0, "last_close": 3000.0,
        "last_completed_at": stamp.isoformat(), "location": "mid_range",
        "trend": "neutral", "phase": "unclear", "candle": {},
    }
    diagnostics = []
    assert ci._candidate_for(entry_context, "H1", {"H1": entry_context}, diagnostics) == []
    assert diagnostics[0]["state"] == "ARMED"
    assert diagnostics[0]["reason_code"] == "WAITING_FOR_MOTHER_BAR_BREAK"
    assert diagnostics[0]["trigger_up"] == 3010.0
    assert diagnostics[0]["trigger_down"] == 2990.0


def test_bible_tweezer_and_star_families_can_create_candidates_at_key_levels():
    stamp = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    for pattern, strategy_id, direction, location, trend in (
        ({
            "name": "tweezer_top", "family": "two_candle_reversal",
            "direction": "bearish", "strength": 0.8, "description": "Matched highs.",
        }, "CB05_TWEEZER_REVERSAL_H1", "sell", "resistance", "bearish"),
        ({
            "name": "morning_star", "family": "three_candle_reversal",
            "direction": "bullish", "strength": 0.8, "description": "Three-candle reversal.",
        }, "CB06_STAR_REVERSAL_H1", "buy", "support", "bullish"),
        ({
            "name": "harami", "family": "harami",
            "direction": "bullish", "strength": 0.65, "description": "Bullish harami.",
        }, "CB07_HARAMI_REVERSAL_H1", "buy", "support", "bullish"),
        ({
            "name": "false_breakout_above_range", "family": "false_breakout",
            "direction": "bearish", "strength": 0.9, "level": 3010.0,
            "description": "Failed range high.",
        }, "CB08_RANGE_FALSE_BREAK_H1", "sell", "mid_range", "neutral"),
        ({
            "name": "dragonfly_doji_bullish_confirmation", "family": "doji_confirmation",
            "direction": "bullish", "strength": 0.8,
            "description": "Bullish candle confirmed a dragonfly doji.",
        }, "CB09_DOJI_CONFIRMATION_H1", "buy", "support", "bullish"),
        ({
            "name": "outside_bar", "family": "outside_bar",
            "direction": "bearish", "strength": 0.9,
            "description": "Bearish outside bar closed near its low.",
        }, "CB10_OUTSIDE_BAR_H1", "sell", "resistance", "bearish"),
        ({
            "name": "range_breakout_down", "family": "range_breakout",
            "direction": "bearish", "strength": 0.9,
            "description": "Completed close below the previous 20-bar range.",
        }, "CB11_RANGE_BREAKOUT_H1", "sell", "mid_range", "bearish"),
    ):
        entry_context = {
            "status": "ready", "regime": "ranging", "patterns": [pattern],
            "atr14": 10.0, "last_close": 3000.0,
            "last_completed_at": stamp.isoformat(), "location": location,
            "support": {"price": 2998.0, "touches": 3, "distance_atr": 0.2},
            "resistance": {"price": 3010.0, "touches": 3, "distance_atr": 0.2},
            "trend": trend, "phase": "unclear", "pullback_fraction": None,
            "candle": {"lower_wick": 2.0, "upper_wick": 2.0},
        }
        contexts = {
            "D1": {"status": "ready", "trend": trend},
            "H4": {"status": "ready", "trend": trend},
            "H1": entry_context,
        }
        candidates = ci._candidate_for(entry_context, "H1", contexts)
        assert candidates, strategy_id
        assert candidates[0]["strategy_id"] == strategy_id
        assert candidates[0]["direction"] == direction


def test_level_watch_exposes_nearby_support_and_resistance_as_armed():
    contexts = {
        "H1": {
            "status": "ready", "last_close": 3000.0,
            "support": {"price": 2998.0, "distance_atr": 0.2, "touches": 3},
            "resistance": {"price": 3005.0, "distance_atr": 0.5, "touches": 2},
        },
        "M15": {"status": "insufficient_data"},
        "M5": {"status": "insufficient_data"},
    }
    watches = ci._build_level_watches(contexts)
    assert len(watches) == 2
    assert all(item["state"] == "ARMED" for item in watches)
    assert {item["direction"] for item in watches} == {"buy", "sell"}



def test_doji_requires_a_later_completed_directional_confirmation():
    stamp = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    bars = [
        _bar(stamp, open_price=3001.0, high=3004.0, low=2998.0, close=3002.0),
        _bar(
            stamp + timedelta(hours=1),
            open_price=3008.0, high=3010.0, low=2990.0, close=3009.0,
        ),
        _bar(
            stamp + timedelta(hours=2),
            open_price=3007.0, high=3016.0, low=3005.0, close=3015.0,
        ),
    ]
    patterns = ci._patterns(bars, atr=8.0)
    assert any(
        item["name"] == "dragonfly_doji_bullish_confirmation"
        and item["family"] == "doji_confirmation"
        and item["direction"] == "bullish"
        for item in patterns
    )


def test_countertrend_key_level_reversal_remains_visible_but_not_triggered():
    stamp = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    entry_context = {
        "status": "ready", "regime": "trending", "patterns": [{
            "name": "bullish_pin_bar", "family": "pin_bar", "direction": "bullish",
            "strength": 0.9, "description": "Bullish rejection at support.",
        }],
        "atr14": 10.0, "last_close": 3000.0,
        "last_completed_at": stamp.isoformat(), "location": "support",
        "support": {"price": 2998.0, "touches": 3, "distance_atr": 0.2},
        "resistance": {"price": 3040.0, "touches": 2, "distance_atr": 4.0},
        "trend": "bearish", "phase": "retracement", "pullback_fraction": 0.4,
        "candle": {"lower_wick": 6.0, "upper_wick": 1.0},
    }
    contexts = {
        "D1": {"status": "ready", "trend": "bearish"},
        "H4": {"status": "ready", "trend": "bearish"},
        "H1": entry_context,
    }
    diagnostics = []
    candidates = ci._candidate_for(
        entry_context, "H1", contexts, diagnostics=diagnostics
    )
    assert candidates == []
    assert diagnostics[0]["state"] == "ARMED"
    assert diagnostics[0]["reason_code"] == "HTF_COUNTERTREND_CONFIRMATION"




def test_neutral_doji_is_armed_for_directional_confirmation_not_rejected():
    stamp = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    entry_context = {
        "status": "ready", "regime": "ranging", "patterns": [{
            "name": "doji", "family": "indecision", "direction": "neutral",
            "strength": 0.9, "description": "Open and close are close.",
        }],
        "atr14": 10.0, "last_close": 3000.0,
        "last_completed_at": stamp.isoformat(), "location": "mid_range",
        "trend": "neutral", "phase": "unclear", "candle": {},
    }
    diagnostics = []
    assert ci._candidate_for(
        entry_context, "H1", {"H1": entry_context}, diagnostics
    ) == []
    assert diagnostics[0]["state"] == "ARMED"
    assert diagnostics[0]["reason_code"] == "WAITING_FOR_DIRECTIONAL_CONFIRMATION"


def test_h1_structure_uses_the_full_extended_broker_history(monkeypatch):
    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    bars = [
        {
            "time": now - timedelta(hours=720 - index),
            "open": 3000.0 + index * 0.01,
            "high": 3002.0 + index * 0.01,
            "low": 2998.0 + index * 0.01,
            "close": 3001.0 + index * 0.01,
            "volume": 100.0,
        }
        for index in range(720)
    ]
    seen_lengths = []

    def capture(points, left=2, right=2):
        seen_lengths.append(len(points))
        return [], []

    monkeypatch.setattr(ci, "_swing_points", capture)
    ci._market_context(bars, "H1")
    assert seen_lengths == [720]


def test_pattern_decision_history_is_bounded_and_deduplicated_per_completed_bar(monkeypatch):
    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)

    def fake_context(bars, timeframe):
        stamp = bars[-1]["time"]
        return {
            "timeframe": timeframe,
            "status": "ready",
            "bars": len(bars),
            "trend": "neutral",
            "regime": "choppy",
            "patterns": [{
                "name": "bullish_pin_bar",
                "family": "pin_bar",
                "direction": "bullish",
                "strength": 0.9,
                "description": "Test pin bar away from range boundary.",
            }],
            "atr14": 10.0,
            "last_close": 3000.0,
            "last_completed_at": stamp.isoformat(),
            "location": "mid_range",
            "support": None,
            "resistance": None,
            "trendline": {"near": False},
            "fibonacci": {"near": False},
            "phase": "unclear",
            "pullback_fraction": None,
            "candle": {"lower_wick": 5.0, "upper_wick": 1.0},
        }

    monkeypatch.setattr(ci, "_market_context", fake_context)
    durations = {"M5": 300, "M15": 900, "H1": 3600, "H4": 14400, "D1": 86400}
    candles = {
        timeframe: [
            _bar(
                now - timedelta(seconds=seconds),
                open_price=3000.0, high=3002.0, low=2998.0, close=3001.0,
            )
        ]
        for timeframe, seconds in durations.items()
    }

    first = ci.analyze_candle_market(candles, now=now)
    assert len(first["pattern_evaluation_history"]) == 3
    assert first["pattern_evaluation_history_counts"]["REJECTED"] == 3
    assert all(
        item["reason_code"] == "CHOPPY_MID_RANGE"
        for item in first["pattern_evaluation_history"]
    )

    repeated = ci.analyze_candle_market(
        candles, previous_state=first, now=now
    )
    assert len(repeated["pattern_evaluation_history"]) == 3
    assert repeated["pattern_evaluation_history_new_events"] == []

    next_now = now + timedelta(minutes=5)
    next_candles = {
        timeframe: [
            _bar(
                next_now - timedelta(seconds=seconds),
                open_price=3000.0, high=3002.0, low=2998.0, close=3001.0,
            )
        ]
        for timeframe, seconds in durations.items()
    }
    advanced = ci.analyze_candle_market(
        next_candles, previous_state=repeated, now=next_now
    )
    assert len(advanced["pattern_evaluation_history"]) == 6
    assert len(advanced["pattern_evaluation_history_new_events"]) == 3
