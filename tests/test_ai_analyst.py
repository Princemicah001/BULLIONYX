import json
from datetime import datetime, timedelta, timezone

from gie.trading.ai_analyst import (
    AITradingAnalyst,
    ANALYST_SYSTEM,
    TRADE_DECISION_MAX_COMPLETION_TOKENS,
    compact_decision_context,
    estimate_groq_request_tokens,
    summarize_candles,
)


def _plan(**overrides):
    result = {
        "action": "buy",
        "confidence": 0.75,
        "stop_distance_usd": 3.0,
        "target_distance_usd": 5.0,
        "thesis": "Closed-bar breakout retest with supportive higher-timeframe structure.",
    }
    result.update(overrides)
    return result


def test_valid_ai_plan_passes_precheck():
    passed, reason = AITradingAnalyst.validate_trade_plan(
        _plan(),
        entry_price=2650.0,
        atr=2.0,
        minimum_rr=1.5,
        minimum_confidence=0.62,
        maximum_stop_atr=3.5,
    )
    assert passed is True
    assert "Passed" in reason


def test_no_trade_is_never_executable():
    passed, reason = AITradingAnalyst.validate_trade_plan(
        _plan(action="no_trade"),
        entry_price=2650.0,
        atr=2.0,
        minimum_rr=1.5,
        minimum_confidence=0.62,
        maximum_stop_atr=3.5,
    )
    assert passed is False
    assert reason == "Closed-bar breakout retest with supportive higher-timeframe structure."


def test_low_conviction_is_rejected():
    passed, reason = AITradingAnalyst.validate_trade_plan(
        _plan(confidence=0.4),
        entry_price=2650.0,
        atr=2.0,
        minimum_rr=1.5,
        minimum_confidence=0.62,
        maximum_stop_atr=3.5,
    )
    assert passed is False
    assert "below configured threshold" in reason


def test_inadequate_reward_risk_is_rejected():
    passed, reason = AITradingAnalyst.validate_trade_plan(
        _plan(stop_distance_usd=3.0, target_distance_usd=3.5),
        entry_price=2650.0,
        atr=2.0,
        minimum_rr=1.5,
        minimum_confidence=0.62,
        maximum_stop_atr=3.5,
    )
    assert passed is False
    assert "below minimum" in reason


def test_excessive_stop_distance_is_rejected():
    passed, reason = AITradingAnalyst.validate_trade_plan(
        _plan(stop_distance_usd=8.0, target_distance_usd=15.0),
        entry_price=2650.0,
        atr=2.0,
        minimum_rr=1.5,
        minimum_confidence=0.62,
        maximum_stop_atr=3.5,
    )
    assert passed is False
    assert "exceeds" in reason


def test_candle_summary_uses_only_closed_bars_and_has_atr():
    now = datetime.now(timezone.utc)
    candles = []
    price = 2600.0
    for index in range(80):
        close = price + index * 0.1
        candles.append({
            "timestamp": now - timedelta(minutes=5 * (80 - index + 2)),
            "open": close - 0.05,
            "high": close + 0.25,
            "low": close - 0.25,
            "close": close,
            "volume": 10,
        })
    summary = summarize_candles(candles, "M5", now=now)
    assert summary["closed_candles"] == 80
    assert summary["atr14_usd"] is not None
    assert summary["ema20"] is not None
    assert summary["ema50"] is not None
    assert summary["trend_hint"] == "bullish"
    assert len(summary["recent_closed_ohlcv"]) <= 24


def test_compact_market_context_fits_conservative_groq_tpm_budget():
    candle_rows = [
        {
            "t": f"2026-12-24T00:{index:02d}:00+00:00",
            "o": 2650.0 + index,
            "h": 2651.5 + index,
            "l": 2649.0 + index,
            "c": 2650.8 + index,
            "v": 120.0,
        }
        for index in range(12)
    ]
    summary = {
        "timeframe": "M5",
        "closed_candles": 120,
        "latest_closed_at": "2026-12-24T00:55:00+00:00",
        "last_close": 2660.8,
        "ema9": 2658.2,
        "ema20": 2655.4,
        "ema50": 2650.1,
        "rsi14": 64.2,
        "adx14": 28.1,
        "plus_di14": 27.4,
        "minus_di14": 12.2,
        "macd_12_26_9": {"line": 1.21, "signal": 0.98, "histogram": 0.23},
        "roc10_pct": 0.15,
        "atr14_usd": 2.4,
        "bollinger_20_2": {"middle": 2655, "upper": 2660, "lower": 2650, "width_pct": 0.37},
        "tick_volume_ratio_vs_prior_20": 1.4,
        "tick_volume_vwap_proxy": 2656.2,
        "trend_hint": "bullish",
        "range_20_high": 2662,
        "range_20_low": 2647,
        "confirmed_swing_highs": [{"at": "2026-12-24T00:00:00+00:00", "price": 2660 + i} for i in range(8)],
        "confirmed_swing_lows": [{"at": "2026-12-24T00:00:00+00:00", "price": 2640 + i} for i in range(8)],
        "possible_bullish_fvgs": [{"from": "a", "to": "b", "lower": 1, "upper": 2} for _ in range(5)],
        "possible_bearish_fvgs": [{"from": "a", "to": "b", "lower": 1, "upper": 2} for _ in range(5)],
        "possible_liquidity_sweep": "none_detected",
        "last_candle_shape": {"direction": "bullish", "body_to_range": 0.7},
        "recent_closed_ohlcv": candle_rows,
    }
    context = {
        "instrument": "XAUUSD",
        "timeframes": {tf: {**summary, "timeframe": tf} for tf in ("M1", "M5", "M15", "H1", "H4", "D1")},
        "raw_macro_observations": [
            {"provider": "FRED", "series_id": f"SERIES_{i}", "value": i, "observed_at": "2026-12-24"}
            for i in range(30)
        ],
        "stored_macro_assessment": {
            "net_bias": "bullish",
            "supporting": ["supportive macro factor " + "x" * 180 for _ in range(8)],
            "opposing": ["opposing macro factor " + "y" * 180 for _ in range(8)],
        },
        "recent_news": {
            "status": "ok",
            "provider": "groq_browser_search",
            "retrieved_at": "2026-12-24T00:00:00+00:00",
            "briefing": "verified news summary " + "n" * 3500,
            "headlines": [
                {"title": "Gold market headline " + "h" * 180, "source": "publisher",
                 "published_at": "2026-12-24", "url": "https://example.com/" + "u" * 250}
                for _ in range(12)
            ],
        },
        "retrieved_research": [
            {"title": "Research title", "source": "publisher", "published_at": "2026-12-24",
             "scope": "research", "passage": "evidence " + "r" * 650}
            for _ in range(3)
        ],
        "owner_guidance": ["guidance " + "g" * 500 for _ in range(12)],
        "hard_limits_read_only": {"min_reward_risk": 1.5, "max_spread_points": 50},
    }

    compact = compact_decision_context(context)
    prompt = json.dumps(compact, separators=(",", ":"))
    estimated = estimate_groq_request_tokens(
        ANALYST_SYSTEM, prompt, TRADE_DECISION_MAX_COMPLETION_TOKENS
    )

    assert len(compact["timeframes"]["M5"]["recent_closed_ohlcv"]) == 3
    assert len(compact["timeframes"]["H1"]["recent_closed_ohlcv"]) == 1
    assert len(compact["raw_macro_observations"]) == 6
    assert len(compact["recent_news"]["headlines"]) == 3
    assert len(compact["recent_news"]["briefing"]) <= 1000
    assert len(compact["retrieved_research"][0]["passage"]) <= 300
    assert len(compact["owner_guidance"]) == 3
    assert estimated <= 6500, f"Compacted prompt estimate {estimated} exceeds 6500 TPM"

