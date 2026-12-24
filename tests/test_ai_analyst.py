from datetime import datetime, timedelta, timezone

from gie.trading.ai_analyst import AITradingAnalyst, summarize_candles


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
