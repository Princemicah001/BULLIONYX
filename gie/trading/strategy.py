"""Stage 4: Technical analysis and trading strategy engine.

Supports two distinct deterministic trading modes on XAUUSD:

* ``SETUP`` -- structured intraday/swing setups (M15/H1 entries aligned with
  H1/H4 structure, S/R-aware stops, ATR-based targets, optional RAG context).
* ``SCALP`` -- fast lower-timeframe scalps (M1/M5 entries aligned with M15
  micro-trend, EMA(9/21/50) ribbon pullback & momentum burst, tight spread
  gate, session liquidity filter, spread-floored SL/TP).

Both live trading and historical backtesting call ``analyze_candles()`` so
backtests exercise the exact same signal rules with zero lookahead.
"""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ..config import get_settings
from .types import (
    Candle,
    MarketCondition,
    MarketConditions,
    SetupType,
    TradeDirection,
    TradeSignal,
)

log = logging.getLogger(__name__)

CANDLE_FIELDS = ("open", "high", "low", "close", "volume")

# Maps MT5/canonical timeframes to Twelve Data DB aliases
_TF_DB_ALIASES: dict[str, tuple[str, ...]] = {
    "M1": ("M1", "1min", "1m"),
    "M5": ("M5", "5min", "5m"),
    "M15": ("M15", "15min", "15m"),
    "M30": ("M30", "30min", "30m"),
    "H1": ("H1", "1h", "60min"),
    "H4": ("H4", "4h"),
    "D1": ("D1", "1day", "1d"),
}


def _symbol_db_aliases(symbol: str) -> list[str]:
    clean = symbol.replace("/", "")
    aliases = [symbol, clean]
    if clean.startswith("XAUUSD"):
        aliases.extend(["XAU/USD", "XAUUSD"])
    return list(dict.fromkeys(aliases))


def _timeframe_db_aliases(timeframe: str) -> list[str]:
    key = timeframe.strip().upper()
    return list(dict.fromkeys((timeframe, key, *_TF_DB_ALIASES.get(key, ()))))


def _pg_quick_check(timeout: float = 0.5) -> bool:
    """Fast TCP probe to avoid 40-second retry stalls when PostgreSQL is offline."""
    import socket
    from urllib.parse import urlparse
    try:
        parsed = urlparse(get_settings().database_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 5432
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _load_candles(symbol: str, timeframe: str, limit: int = 500) -> list[Candle]:
    """Load recent candles from PostgreSQL ``market_observations`` (fallback source)."""
    if not _pg_quick_check():
        return []
    try:
        from ..db import connect  # noqa: PLC0415

        series_ids = [
            f"{sym}:{tf}"
            for sym in _symbol_db_aliases(symbol)
            for tf in _timeframe_db_aliases(timeframe)
        ]
        with connect() as conn:
            rows = conn.execute(
                """SELECT observed_at, open, high, low, close, volume
                     FROM market_observations
                    WHERE provider IN ('mt5', 'twelve_data')
                      AND series_id = ANY(%s)
                    ORDER BY observed_at DESC
                    LIMIT %s""",
                (series_ids, limit),
            ).fetchall()
    except Exception as exc:
        log.debug("DB candle fallback unavailable for %s %s: %s", symbol, timeframe, exc)
        return []

    rows = sorted(rows, key=lambda r: r["observed_at"])
    candles: list[Candle] = []
    for row in rows:
        if row["close"] is None:
            continue
        candles.append(Candle(
            timestamp=row["observed_at"],
            open=float(row["open"] if row["open"] is not None else row["close"]),
            high=float(row["high"] if row["high"] is not None else row["close"]),
            low=float(row["low"] if row["low"] is not None else row["close"]),
            close=float(row["close"]),
            volume=float(row["volume"]) if row["volume"] is not None else None,
        ))
    return candles


def _load_latest_candles(symbol: str, timeframe: str, limit: int = 200) -> list[Candle]:
    return _load_candles(symbol, timeframe, limit=limit)


# ---------------------------------------------------------------------------
# Technical indicators (deterministic, pure Python)
# ---------------------------------------------------------------------------


def _sma(values: list[float], period: int) -> list[float | None]:
    if period < 1:
        return [None] * len(values)
    out: list[float | None] = []
    running = 0.0
    for i, v in enumerate(values):
        running += v
        if i >= period:
            running -= values[i - period]
        if i < period - 1:
            out.append(None)
        else:
            out.append(running / period)
    return out


def _ema(values: list[float], period: int) -> list[float | None]:
    if not values or period < 1:
        return [None] * len(values)
    alpha = 2.0 / (period + 1.0)
    out: list[float | None] = [None] * len(values)
    out[0] = values[0]
    for i in range(1, len(values)):
        prev = out[i - 1] if out[i - 1] is not None else values[i]
        out[i] = alpha * values[i] + (1.0 - alpha) * prev
    return out


def _rsi(values: list[float], period: int = 14) -> list[float | None]:
    if len(values) < period + 1 or period < 1:
        return [None] * len(values)
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]
    out: list[float | None] = [None] * len(values)

    def _calc(ag: float, al: float) -> float:
        if al == 0.0:
            return 100.0 if ag > 0.0 else 50.0
        rs = ag / al
        return 100.0 - (100.0 / (1.0 + rs))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    out[period] = _calc(avg_gain, avg_loss)
    for i in range(period + 1, len(values)):
        avg_gain = (avg_gain * (period - 1) + gains[i - 1]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i - 1]) / period
        out[i] = _calc(avg_gain, avg_loss)
    return out


def _macd(values: list[float], fast: int = 12, slow: int = 26, signal: int = 9):
    ema_fast = _ema(values, fast)
    ema_slow = _ema(values, slow)
    macd_line: list[float | None] = [
        (ema_fast[i] - ema_slow[i]) if ema_fast[i] is not None and ema_slow[i] is not None else None
        for i in range(len(values))
    ]
    signal_line: list[float | None] = [None] * len(values)
    macd_values = [m for m in macd_line if m is not None]
    if macd_values:
        sig = _ema(macd_values, signal)
        idx = 0
        for i in range(len(values)):
            if macd_line[i] is not None:
                signal_line[i] = sig[idx]
                idx += 1
    histogram: list[float | None] = [
        (macd_line[i] - signal_line[i]) if macd_line[i] is not None and signal_line[i] is not None else None
        for i in range(len(values))
    ]
    return macd_line, signal_line, histogram


def _atr(candles: list[Candle], period: int = 14) -> list[float | None]:
    if len(candles) < 2 or period < 1:
        return [None] * len(candles)
    true_ranges: list[float] = []
    for i in range(1, len(candles)):
        c = candles[i]
        prev_c = candles[i - 1]
        true_ranges.append(max(
            c.high - c.low,
            abs(c.high - prev_c.close),
            abs(c.low - prev_c.close),
        ))
    out: list[float | None] = [None] * len(candles)
    if len(true_ranges) < period:
        return out
    avg_tr = sum(true_ranges[:period]) / period
    out[period] = avg_tr
    for i in range(period, len(true_ranges)):
        avg_tr = (avg_tr * (period - 1) + true_ranges[i]) / period
        out[i + 1] = avg_tr
    return out


def _bollinger(values: list[float], period: int = 20, num_std: float = 2.0):
    mid = _sma(values, period)
    upper: list[float | None] = [None] * len(values)
    lower: list[float | None] = [None] * len(values)
    for i in range(period - 1, len(values)):
        m = mid[i]
        if m is None:
            continue
        window = values[i - period + 1 : i + 1]
        var = sum((x - m) ** 2 for x in window) / period
        std = math.sqrt(var)
        upper[i] = m + num_std * std
        lower[i] = m - num_std * std
    return upper, mid, lower


def _vwap(candles: list[Candle], lookback: int = 60) -> float | None:
    if not candles:
        return None
    recent = candles[-lookback:]
    total_vol = 0.0
    total_pv = 0.0
    for c in recent:
        tp = (c.high + c.low + c.close) / 3.0
        vol = c.volume if c.volume and c.volume > 0 else 1.0
        total_pv += tp * vol
        total_vol += vol
    return (total_pv / total_vol) if total_vol > 0 else None


def _donchian(candles: list[Candle], period: int = 20):
    upper: list[float | None] = [None] * len(candles)
    lower: list[float | None] = [None] * len(candles)
    for i in range(period - 1, len(candles)):
        window = candles[i - period + 1 : i + 1]
        upper[i] = max(c.high for c in window)
        lower[i] = min(c.low for c in window)
    return upper, lower


def _pivot_points(candles: list[Candle]):
    if len(candles) < 2:
        return None
    prev = candles[-2]
    pp = (prev.high + prev.low + prev.close) / 3.0
    return {
        "pp": pp,
        "r1": 2 * pp - prev.low,
        "s1": 2 * pp - prev.high,
        "r2": pp + (prev.high - prev.low),
        "s2": pp - (prev.high - prev.low),
    }


def detect_session(ts: datetime | None = None) -> str:
    """Identify the active forex/gold trading session from UTC hour."""
    now = ts or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    hour = now.hour
    if 12 <= hour < 16:
        return "london_ny_overlap"
    if 7 <= hour < 12:
        return "london"
    if 16 <= hour < 21:
        return "new_york"
    if 0 <= hour < 7:
        return "asia"
    return "rollover"


# ---------------------------------------------------------------------------
# Market structure analysis
# ---------------------------------------------------------------------------


def _detect_trend(candles: list[Candle], lookback: int = 60, fast_period: int = 20, slow_period: int = 50) -> dict[str, Any]:
    if not candles:
        return {"direction": "neutral", "strength": 0.0, "ema_fast": 0.0, "ema_slow": 0.0}
    recent = candles[-min(lookback, len(candles)) :]
    closes = [c.close for c in recent]
    highs = [c.high for c in recent]
    lows = [c.low for c in recent]

    ema_fast = _ema(closes, fast_period)
    ema_slow = _ema(closes, slow_period)
    fast_val = ema_fast[-1] if ema_fast[-1] is not None else closes[-1]
    slow_val = ema_slow[-1] if ema_slow[-1] is not None else closes[-1]

    # Swing analysis: higher highs / higher lows = uptrend
    swing_highs: list[float] = []
    swing_lows: list[float] = []
    for i in range(2, len(recent) - 2):
        if highs[i] >= max(highs[i - 2 : i + 3]):
            swing_highs.append(highs[i])
        if lows[i] <= min(lows[i - 2 : i + 3]):
            swing_lows.append(lows[i])

    hh_count = sum(1 for i in range(1, len(swing_highs)) if swing_highs[i] > swing_highs[i - 1])
    lh_count = sum(1 for i in range(1, len(swing_highs)) if swing_highs[i] < swing_highs[i - 1])
    hl_count = sum(1 for i in range(1, len(swing_lows)) if swing_lows[i] > swing_lows[i - 1])
    ll_count = sum(1 for i in range(1, len(swing_lows)) if swing_lows[i] < swing_lows[i - 1])

    bullish_swings = hh_count + hl_count
    bearish_swings = lh_count + ll_count
    total_swings = bullish_swings + bearish_swings

    # Slope of fast EMA over last 5 bars adds confirmation on smooth trends
    slope = 0.0
    if len(ema_fast) >= 6 and ema_fast[-6] is not None and ema_fast[-6] != 0:
        slope = (fast_val - ema_fast[-6]) / ema_fast[-6]

    # Require meaningful EMA separation and slope when no swing structure confirms the trend
    ema_sep = abs(fast_val - slow_val) / slow_val if slow_val > 0 else 0.0
    min_slope = 0.00015
    min_sep = 0.00015

    if fast_val > slow_val and (bullish_swings > bearish_swings or (total_swings == 0 and slope > min_slope and ema_sep > min_sep)):
        direction = "bullish"
        swing_ratio = (bullish_swings / total_swings) if total_swings > 0 else 0.7
        strength = min(1.0, max(0.5, swing_ratio * 0.85 + (0.15 if closes[-1] > fast_val else 0.0)))
    elif fast_val < slow_val and (bearish_swings > bullish_swings or (total_swings == 0 and slope < -min_slope and ema_sep > min_sep)):
        direction = "bearish"
        swing_ratio = (bearish_swings / total_swings) if total_swings > 0 else 0.7
        strength = min(1.0, max(0.5, swing_ratio * 0.85 + (0.15 if closes[-1] < fast_val else 0.0)))
    elif fast_val > slow_val and slope > 0.0003 and ema_sep > min_sep and closes[-1] > fast_val:
        direction = "bullish"
        strength = 0.55
    elif fast_val < slow_val and slope < -0.0003 and ema_sep > min_sep and closes[-1] < fast_val:
        direction = "bearish"
        strength = 0.55
    else:
        direction = "neutral"
        strength = 0.3

    return {
        "direction": direction,
        "strength": round(strength, 3),
        "ema_fast": round(fast_val, 4),
        "ema_slow": round(slow_val, 4),
        "ema_slope": round(slope, 6),
        "price_above_ema_fast": closes[-1] > fast_val,
        "price_above_ema_slow": closes[-1] > slow_val,
        "higher_highs": hh_count,
        "lower_highs": lh_count,
        "higher_lows": hl_count,
        "lower_lows": ll_count,
    }


def _detect_support_resistance(candles: list[Candle], lookback: int = 100) -> dict[str, list[float]]:
    if len(candles) < 20:
        return {"support": [], "resistance": []}
    recent = candles[-lookback:]
    highs = [c.high for c in recent]
    lows = [c.low for c in recent]
    closes = [c.close for c in recent]

    resistance: list[float] = []
    support: list[float] = []
    for i in range(3, len(recent) - 3):
        if highs[i] == max(highs[i - 3 : i + 4]):
            resistance.append(highs[i])
        if lows[i] == min(lows[i - 3 : i + 4]):
            support.append(lows[i])

    def cluster(levels: list[float], tolerance_pct: float = 0.0025) -> list[float]:
        if not levels:
            return []
        sorted_levels = sorted(levels)
        clusters: list[list[float]] = [[sorted_levels[0]]]
        for lv in sorted_levels[1:]:
            base = clusters[-1][-1]
            if base > 0 and abs(lv - base) / base <= tolerance_pct:
                clusters[-1].append(lv)
            else:
                clusters.append([lv])
        return [round(sum(c) / len(c), 4) for c in clusters]

    current_price = closes[-1]
    resistance_clustered = [r for r in cluster(resistance) if r > current_price * 0.998]
    support_clustered = [s for s in cluster(support) if s < current_price * 1.002]
    return {
        "resistance": resistance_clustered[:6],
        "support": support_clustered[-6:],
    }


def _detect_volatility(candles: list[Candle], period: int = 14) -> dict[str, Any]:
    if len(candles) < period + 1:
        return {"atr": 0.0, "atr_pct": 0.0, "regime": "unknown", "expanding": False}
    atr_values = _atr(candles, period)
    atr = atr_values[-1] if atr_values[-1] is not None else 0.0
    price = candles[-1].close
    atr_pct = (atr / price) if price else 0.0

    # Relative volatility compared to baseline ATR over recent bars handles any timeframe
    valid_atrs = [a for a in atr_values[-60:] if a is not None]
    baseline = (sum(valid_atrs) / len(valid_atrs)) if valid_atrs else atr
    rel_vol = (atr / baseline) if baseline > 0 else 1.0

    if rel_vol < 0.65:
        regime = "low"
    elif rel_vol < 1.35:
        regime = "normal"
    elif rel_vol < 2.0:
        regime = "high"
    else:
        regime = "extreme"

    prev_atr = atr_values[-2] if len(atr_values) > 1 and atr_values[-2] is not None else atr
    expanding = atr > prev_atr * 1.15 if prev_atr > 0 else False

    return {
        "atr": round(atr, 4),
        "atr_pct": round(atr_pct, 6),
        "relative_volatility": round(rel_vol, 3),
        "regime": regime,
        "expanding": expanding,
    }


def _momentum_analysis(closes: list[float], rsi_period: int = 14) -> dict[str, Any]:
    if len(closes) < 35:
        return {
            "rsi": None, "macd": None, "macd_signal": None, "macd_histogram": None,
            "macd_bullish": False, "momentum": "neutral", "roc_10": 0.0, "roc_20": 0.0,
        }
    rsi_values = _rsi(closes, rsi_period)
    rsi = rsi_values[-1] if rsi_values[-1] is not None else None
    macd_line, signal_line, histogram = _macd(closes)
    macd_val = macd_line[-1] if macd_line[-1] is not None else None
    sig_val = signal_line[-1] if signal_line[-1] is not None else None
    hist_val = histogram[-1] if histogram[-1] is not None else None
    prev_hist = histogram[-2] if len(histogram) >= 2 else None

    momentum = "neutral"
    if macd_val is not None and sig_val is not None:
        if macd_val > sig_val and (hist_val is not None and hist_val >= 0):
            momentum = "bullish"
        elif macd_val < sig_val and (hist_val is not None and hist_val <= 0):
            momentum = "bearish"
    if rsi is not None:
        if rsi >= 75:
            momentum = "overbought"
        elif rsi <= 25:
            momentum = "oversold"

    roc_10 = (closes[-1] / closes[-11] - 1) * 100 if len(closes) > 10 and closes[-11] else 0.0
    roc_20 = (closes[-1] / closes[-21] - 1) * 100 if len(closes) > 20 and closes[-21] else 0.0

    return {
        "rsi": round(rsi, 2) if rsi is not None else None,
        "rsi_overbought": bool(rsi is not None and rsi > 70),
        "rsi_oversold": bool(rsi is not None and rsi < 30),
        "macd": round(macd_val, 4) if macd_val is not None else None,
        "macd_signal": round(sig_val, 4) if sig_val is not None else None,
        "macd_histogram": round(hist_val, 4) if hist_val is not None else None,
        "macd_hist_rising": bool(hist_val is not None and prev_hist is not None and hist_val > prev_hist),
        "macd_bullish": bool(macd_val is not None and sig_val is not None and macd_val > sig_val),
        "macd_bearish": bool(macd_val is not None and sig_val is not None and macd_val < sig_val),
        "momentum": momentum,
        "roc_10": round(roc_10, 4),
        "roc_20": round(roc_20, 4),
    }


def _price_action(candles: list[Candle]) -> dict[str, Any]:
    if len(candles) < 3:
        return {"patterns": []}
    last = candles[-1]
    prev = candles[-2]
    body = abs(last.close - last.open)
    upper_wick = last.high - max(last.open, last.close)
    lower_wick = min(last.open, last.close) - last.low
    total_range = last.high - last.low
    min_body = max(body, total_range * 0.08)

    pin_bar_bullish = total_range > 0 and lower_wick >= min_body * 2.0 and upper_wick <= total_range * 0.25 and last.close >= last.open
    pin_bar_bearish = total_range > 0 and upper_wick >= min_body * 2.0 and lower_wick <= total_range * 0.25 and last.close <= last.open

    engulfing_bullish = (
        last.close > last.open and prev.close < prev.open
        and last.open <= prev.close and last.close >= prev.open
    )
    engulfing_bearish = (
        last.close < last.open and prev.close > prev.open
        and last.open >= prev.close and last.close <= prev.open
    )

    inside_bar = last.high < prev.high and last.low > prev.low
    outside_bar = last.high > prev.high and last.low < prev.low
    breakout_up = len(candles) >= 22 and last.close > max(c.high for c in candles[-22:-1])
    breakdown_dn = len(candles) >= 22 and last.close < min(c.low for c in candles[-22:-1])

    close_position = (last.close - last.low) / total_range if total_range > 0 else 0.5

    signals: list[str] = []
    if pin_bar_bullish:
        signals.append("bullish_pin_bar")
    if pin_bar_bearish:
        signals.append("bearish_pin_bar")
    if engulfing_bullish:
        signals.append("bullish_engulfing")
    if engulfing_bearish:
        signals.append("bearish_engulfing")
    if inside_bar:
        signals.append("inside_bar_consolidation")
    if outside_bar:
        signals.append("outside_bar_breakout")
    if breakout_up:
        signals.append("donchian_breakout_up")
    if breakdown_dn:
        signals.append("donchian_breakdown_down")

    return {
        "last_close": round(last.close, 4),
        "last_open": round(last.open, 4),
        "body_pct_of_range": round(body / total_range, 3) if total_range > 0 else 0.0,
        "close_position": round(close_position, 3),
        "patterns": signals,
        "is_rejection": bool(pin_bar_bullish or pin_bar_bearish),
    }


def _evaluate_mtf_candles(trend_candles_map: dict[str, list[Candle]]) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for tf, candles in trend_candles_map.items():
        if len(candles) < 50:
            results[tf] = {"error": "insufficient_data"}
            continue
        trend = _detect_trend(candles, lookback=min(100, len(candles)))
        results[tf] = {
            "direction": trend["direction"],
            "strength": trend["strength"],
            "price": candles[-1].close,
            "ema20": trend["ema_fast"],
            "ema50": trend["ema_slow"],
        }
    directions = [r["direction"] for r in results.values() if "direction" in r]
    if not directions:
        alignment = "unknown"
    elif all(d == directions[0] for d in directions):
        alignment = f"aligned_{directions[0]}"
    elif "bullish" in directions and "bearish" in directions:
        alignment = "conflicting"
    elif directions.count("neutral") > len(directions) / 2:
        alignment = "mixed_neutral"
    else:
        non_neutral = [d for d in directions if d != "neutral"]
        alignment = f"leaning_{non_neutral[0]}" if non_neutral and len(set(non_neutral)) == 1 else "mixed_neutral"
    return {"timeframes": results, "alignment": alignment}


def _multi_timeframe_alignment(symbol: str, timeframes: list[str] | None = None) -> dict[str, Any]:
    if timeframes is None:
        timeframes = ["H1", "H4"]
    trend_map = {tf: _load_candles(symbol, tf, limit=120) for tf in timeframes}
    return _evaluate_mtf_candles(trend_map)


# ---------------------------------------------------------------------------
# Historical context from research corpus (Stage 1 integration)
# ---------------------------------------------------------------------------


def _retrieve_historical_context(query: str, top_k: int = 3) -> list[str]:
    if not _pg_quick_check():
        return []
    try:
        from ..rag import retrieve  # noqa: PLC0415

        rows = retrieve(query, top_k=top_k)
        evidence: list[str] = []
        for row in rows:
            content = str(row.get("content", ""))[:400]
            source = row.get("source_name") or row.get("canonical_url") or "research"
            evidence.append(f"[{source}] {content}")
        return evidence
    except Exception as exc:  # pragma: no cover
        log.debug("Historical context retrieval skipped: %s", exc)
        return []


# ---------------------------------------------------------------------------
# Strategy engine
# ---------------------------------------------------------------------------


@dataclass
class StrategyConfig:
    symbol: str = "XAUUSD"
    setup_type: SetupType = SetupType.SETUP
    entry_timeframe: str = "M15"
    trend_timeframes: list[str] = field(default_factory=lambda: ["H1", "H4"])
    min_confidence: float = 0.55
    min_risk_reward: float = 1.5
    atr_sl_multiplier: float = 1.8
    atr_tp_multiplier: float = 3.2
    require_trend_alignment: bool = True
    news_blackout_active: bool = False
    include_rag_context: bool = True
    # Scalping parameters
    max_scalp_spread_points: float = 35.0
    scalp_min_stop_spread_mult: float = 2.5
    point: float = 0.01
    digits: int = 2


def make_setup_config(symbol: str = "XAUUSD", entry_timeframe: str = "M15", trend_timeframes: list[str] | None = None) -> StrategyConfig:
    settings = get_settings()
    return StrategyConfig(
        symbol=symbol,
        setup_type=SetupType.SETUP,
        entry_timeframe=entry_timeframe or settings.setup_entry_timeframe,
        trend_timeframes=list(trend_timeframes or settings.setup_trend_timeframes),
        min_confidence=0.55,
        min_risk_reward=max(1.5, settings.min_risk_reward_ratio),
        atr_sl_multiplier=1.8,
        atr_tp_multiplier=3.2,
        require_trend_alignment=True,
        include_rag_context=True,
    )


def make_scalp_config(symbol: str = "XAUUSD", entry_timeframe: str = "M5", trend_timeframes: list[str] | None = None) -> StrategyConfig:
    settings = get_settings()
    return StrategyConfig(
        symbol=symbol,
        setup_type=SetupType.SCALP,
        entry_timeframe=entry_timeframe or settings.scalp_entry_timeframe,
        trend_timeframes=list(trend_timeframes or settings.scalp_trend_timeframes),
        min_confidence=0.55,
        min_risk_reward=max(1.5, settings.min_risk_reward_ratio),
        atr_sl_multiplier=1.2,
        atr_tp_multiplier=2.0,
        require_trend_alignment=False,
        include_rag_context=False,  # fast path for scalping
        max_scalp_spread_points=settings.max_scalp_spread_points,
    )


class StrategyEngine:
    """Deterministic technical strategy engine supporting SETUP and SCALP modes."""

    def __init__(self, config: StrategyConfig | None = None):
        self.config = config or StrategyConfig()
        self.settings = get_settings()

    def analyze(
        self,
        candles: list[Candle] | None = None,
        trend_candles: dict[str, list[Candle]] | None = None,
        spread_points: float | None = None,
        live_bid: float | None = None,
        live_ask: float | None = None,
    ) -> TradeSignal:
        """Analyze provided candles (or fallback to DB candles) and return a TradeSignal."""
        symbol = self.config.symbol
        if candles is None:
            candles = _load_candles(symbol, self.config.entry_timeframe, limit=300)
        if trend_candles is None and self.config.trend_timeframes:
            trend_candles = {
                tf: _load_candles(symbol, tf, limit=120)
                for tf in self.config.trend_timeframes
            }
        return self.analyze_candles(
            candles=candles,
            trend_candles=trend_candles,
            spread_points=spread_points,
            live_bid=live_bid,
            live_ask=live_ask,
            use_rag=self.config.include_rag_context,
        )

    def analyze_candles(
        self,
        candles: list[Candle],
        trend_candles: dict[str, list[Candle]] | None = None,
        spread_points: float | None = None,
        live_bid: float | None = None,
        live_ask: float | None = None,
        use_rag: bool = False,
    ) -> TradeSignal:
        """Pure candle-based analysis shared by live execution and backtesting."""
        cfg = self.config
        if cfg.setup_type == SetupType.SCALP:
            return self._analyze_scalp(
                candles=candles,
                trend_candles=trend_candles or {},
                spread_points=spread_points,
                live_bid=live_bid,
                live_ask=live_ask,
            )
        return self._analyze_setup(
            candles=candles,
            trend_candles=trend_candles or {},
            spread_points=spread_points,
            live_bid=live_bid,
            live_ask=live_ask,
            use_rag=use_rag,
        )

    def _no_trade(self, reason: str, market_conditions: MarketConditions | None = None, mtf: dict[str, Any] | None = None, ts: datetime | None = None, atr: float = 0.0) -> TradeSignal:
        return TradeSignal(
            signal_id=f"sig-{uuid.uuid4().hex[:12]}",
            symbol=self.config.symbol,
            direction=TradeDirection.NO_TRADE,
            entry_price=None,
            stop_loss=None,
            take_profit=None,
            confidence=0.0,
            reasoning=reason,
            evidence=[],
            market_conditions=market_conditions,
            timeframe_alignment=mtf or {},
            technical_score=0.0,
            setup_type=self.config.setup_type,
            timeframe=self.config.entry_timeframe,
            invalidation="",
            atr=round(atr, 4),
            timestamp=ts or datetime.now(timezone.utc),
        )

    def _analyze_setup(
        self,
        candles: list[Candle],
        trend_candles: dict[str, list[Candle]],
        spread_points: float | None,
        live_bid: float | None,
        live_ask: float | None,
        use_rag: bool,
    ) -> TradeSignal:
        cfg = self.config
        if len(candles) < 60:
            return self._no_trade(f"Insufficient candle data ({len(candles)} < 60) for setup analysis.")

        last_ts = candles[-1].timestamp
        closes = [c.close for c in candles]
        current_price = closes[-1]
        session = detect_session(last_ts)

        trend = _detect_trend(candles)
        levels = _detect_support_resistance(candles)
        vol = _detect_volatility(candles)
        mom = _momentum_analysis(closes)
        action = _price_action(candles)
        mtf = _evaluate_mtf_candles(trend_candles) if trend_candles else {"timeframes": {}, "alignment": "unknown"}

        condition = MarketCondition.RANGING
        if trend["strength"] >= 0.55 and vol["regime"] in ("low", "normal", "high"):
            condition = MarketCondition.TRENDING
        elif vol["regime"] == "extreme":
            condition = MarketCondition.VOLATILE
        elif mtf["alignment"] == "conflicting":
            condition = MarketCondition.UNSTABLE

        market_conditions = MarketConditions(
            condition=condition,
            trend_direction=trend["direction"],
            trend_strength=trend["strength"],
            support_levels=levels.get("support", []),
            resistance_levels=levels.get("resistance", []),
            key_levels=levels.get("support", []) + levels.get("resistance", []),
            volatility=vol["atr_pct"],
            session=session,
            spread=spread_points or 0.0,
            timestamp=last_ts,
        )

        tf_alignment = mtf.get("alignment", "unknown")
        rsi = mom.get("rsi")
        macd_bullish = mom.get("macd_bullish", False)
        macd_bearish = mom.get("macd_bearish", False)
        roc_10 = mom.get("roc_10", 0.0)
        patterns = set(action.get("patterns", []))
        bullish_patterns = {"bullish_pin_bar", "bullish_engulfing", "outside_bar_breakout", "donchian_breakout_up"}
        bearish_patterns = {"bearish_pin_bar", "bearish_engulfing", "donchian_breakdown_down"}

        # Independent scoring avoids the mixed-score cancellation bug
        long_score = 0.0
        short_score = 0.0
        long_reasons: list[str] = []
        short_reasons: list[str] = []

        if trend["direction"] == "bullish":
            long_score += 0.25
            long_reasons.append(f"bullish_trend_structure({trend['strength']:.2f})")
        elif trend["direction"] == "bearish":
            short_score += 0.25
            short_reasons.append(f"bearish_trend_structure({trend['strength']:.2f})")

        if tf_alignment in ("aligned_bullish", "leaning_bullish"):
            long_score += 0.20 if tf_alignment == "aligned_bullish" else 0.12
            long_reasons.append(f"mtf_{tf_alignment}")
        elif tf_alignment in ("aligned_bearish", "leaning_bearish"):
            short_score += 0.20 if tf_alignment == "aligned_bearish" else 0.12
            short_reasons.append(f"mtf_{tf_alignment}")

        if rsi is not None:
            if 50 < rsi < 70:
                long_score += 0.15
                long_reasons.append(f"rsi_bullish({rsi:.1f})")
            elif 30 < rsi < 50:
                short_score += 0.15
                short_reasons.append(f"rsi_bearish({rsi:.1f})")
            elif rsi <= 30 and trend["direction"] != "bearish":
                long_score += 0.10
                long_reasons.append(f"rsi_oversold_bounce({rsi:.1f})")
            elif rsi >= 70 and trend["direction"] != "bullish":
                short_score += 0.10
                short_reasons.append(f"rsi_overbought_pullback({rsi:.1f})")

        if macd_bullish:
            long_score += 0.15
            long_reasons.append("macd_bullish")
        elif macd_bearish:
            short_score += 0.15
            short_reasons.append("macd_bearish")

        if roc_10 > 0.02:
            long_score += 0.10
            long_reasons.append(f"roc10_pos({roc_10:.2f}%)")
        elif roc_10 < -0.02:
            short_score += 0.10
            short_reasons.append(f"roc10_neg({roc_10:.2f}%)")

        bull_pa = patterns & bullish_patterns
        bear_pa = patterns & bearish_patterns
        if bull_pa:
            long_score += 0.15
            long_reasons.append(f"price_action({','.join(sorted(bull_pa))})")
        if bear_pa:
            short_score += 0.15
            short_reasons.append(f"price_action({','.join(sorted(bear_pa))})")

        direction = TradeDirection.NO_TRADE
        raw_score = 0.0
        reasoning_parts: list[str] = []

        if tf_alignment == "conflicting" and cfg.require_trend_alignment:
            reasoning_parts.append(f"Conflicting higher-timeframe trend alignment ({tf_alignment})")
        elif trend["direction"] == "neutral" and tf_alignment in ("unknown", "mixed_neutral") and max(long_score, short_score) < 0.65:
            reasoning_parts.append(
                f"Choppy/neutral market structure (trend=neutral, mtf={tf_alignment}, "
                f"long={long_score:.2f}, short={short_score:.2f}) -- staying flat"
            )
        elif long_score > short_score and (long_score - short_score) >= 0.25:
            if cfg.require_trend_alignment and tf_alignment in ("aligned_bearish", "leaning_bearish"):
                reasoning_parts.append("Long setup blocked by bearish higher-timeframe bias")
            else:
                direction = TradeDirection.BUY
                raw_score = long_score
                reasoning_parts.append(f"Long setup: {', '.join(long_reasons)}")
        elif short_score > long_score and (short_score - long_score) >= 0.25:
            if cfg.require_trend_alignment and tf_alignment in ("aligned_bullish", "leaning_bullish"):
                reasoning_parts.append("Short setup blocked by bullish higher-timeframe bias")
            else:
                direction = TradeDirection.SELL
                raw_score = short_score
                reasoning_parts.append(f"Short setup: {', '.join(short_reasons)}")
        else:
            reasoning_parts.append(
                f"No clear directional edge (long={long_score:.2f}, short={short_score:.2f}, "
                f"trend={trend['direction']}, mtf={tf_alignment})"
            )

        confidence = raw_score
        if vol["regime"] == "extreme":
            confidence *= 0.55
            reasoning_parts.append("Extreme volatility regime -- confidence penalized")
        elif vol["expanding"]:
            confidence *= 0.85
            reasoning_parts.append("ATR expanding -- confidence slightly reduced")

        if session == "rollover":
            confidence *= 0.65
            reasoning_parts.append("Rollover session -- thin liquidity")

        if cfg.news_blackout_active:
            confidence *= 0.4
            reasoning_parts.append("News blackout active")

        confidence = round(min(1.0, max(0.0, confidence)), 3)
        atr = vol["atr"] or (current_price * 0.004)
        spread_price = (spread_points * cfg.point) if spread_points is not None else 0.20

        entry_price: float | None = None
        stop_loss: float | None = None
        take_profit: float | None = None
        invalidation = ""

        if direction in (TradeDirection.BUY, TradeDirection.SELL):
            px_digits = max(0, int(cfg.digits))
            if direction == TradeDirection.BUY:
                entry_price = round(live_ask if live_ask is not None else current_price, px_digits)
            else:
                entry_price = round(live_bid if live_bid is not None else current_price, px_digits)

            min_sl_dist = max(spread_price * 3.0, entry_price * 0.0008)
            sl_distance = max(atr * cfg.atr_sl_multiplier, min_sl_dist)
            target_rr = max(cfg.min_risk_reward, cfg.atr_tp_multiplier / cfg.atr_sl_multiplier)

            if direction == TradeDirection.BUY:
                stop_loss = round(entry_price - sl_distance, px_digits)
                supports = [s for s in levels.get("support", []) if s < entry_price]
                if supports:
                    nearest_sup = max(supports)
                    candidate_sl = round(nearest_sup - atr * 0.35, px_digits)
                    if min_sl_dist <= (entry_price - candidate_sl) <= sl_distance * 1.15:
                        stop_loss = candidate_sl
                        sl_distance = entry_price - stop_loss
                take_profit = round(entry_price + sl_distance * target_rr, px_digits)
                invalidation = f"Close below {stop_loss:.{px_digits}f} or H1 trend flips bearish"
            else:
                stop_loss = round(entry_price + sl_distance, px_digits)
                resistances = [r for r in levels.get("resistance", []) if r > entry_price]
                if resistances:
                    nearest_res = min(resistances)
                    candidate_sl = round(nearest_res + atr * 0.35, px_digits)
                    if min_sl_dist <= (candidate_sl - entry_price) <= sl_distance * 1.15:
                        stop_loss = candidate_sl
                        sl_distance = stop_loss - entry_price
                take_profit = round(entry_price - sl_distance * target_rr, px_digits)
                invalidation = f"Close above {stop_loss:.{px_digits}f} or H1 trend flips bullish"

            # Final gates
            if confidence < cfg.min_confidence:
                direction = TradeDirection.NO_TRADE
                reasoning_parts.append(f"Confidence {confidence:.2f} < minimum {cfg.min_confidence:.2f}")
            else:
                risk = abs(entry_price - stop_loss)
                reward = abs(take_profit - entry_price)
                rr = (reward / risk) if risk > 0 else 0.0
                if rr < cfg.min_risk_reward:
                    direction = TradeDirection.NO_TRADE
                    reasoning_parts.append(f"R:R {rr:.2f} < minimum {cfg.min_risk_reward:.2f}")

        evidence: list[str] = list(long_reasons if direction == TradeDirection.BUY else short_reasons)
        if use_rag:
            query = f"XAUUSD gold {trend['direction']} {condition.value} {session} ATR volatility"
            evidence.extend(_retrieve_historical_context(query, top_k=3))

        return TradeSignal(
            signal_id=f"sig-{uuid.uuid4().hex[:12]}",
            symbol=cfg.symbol,
            direction=direction,
            entry_price=entry_price if direction != TradeDirection.NO_TRADE else None,
            stop_loss=stop_loss if direction != TradeDirection.NO_TRADE else None,
            take_profit=take_profit if direction != TradeDirection.NO_TRADE else None,
            confidence=confidence,
            reasoning="; ".join(reasoning_parts),
            evidence=evidence,
            market_conditions=market_conditions,
            timeframe_alignment=mtf,
            technical_score=round(raw_score, 3),
            setup_type=SetupType.SETUP,
            timeframe=cfg.entry_timeframe,
            invalidation=invalidation if direction != TradeDirection.NO_TRADE else "",
            atr=round(atr, 4),
            timestamp=last_ts,
        )

    def _analyze_scalp(
        self,
        candles: list[Candle],
        trend_candles: dict[str, list[Candle]],
        spread_points: float | None,
        live_bid: float | None,
        live_ask: float | None,
    ) -> TradeSignal:
        """Fast lower-timeframe scalping strategy (EMA 9/21/50 + VWAP + RSI7 + PA)."""
        cfg = self.config
        if len(candles) < 55:
            return self._no_trade(f"Insufficient candle data ({len(candles)} < 55) for scalp analysis.")

        last_ts = candles[-1].timestamp
        closes = [c.close for c in candles]
        current_price = closes[-1]
        session = detect_session(last_ts)
        vol = _detect_volatility(candles, period=14)
        atr = vol["atr"] or (current_price * 0.0012)
        levels = _detect_support_resistance(candles, lookback=60)
        mtf = _evaluate_mtf_candles(trend_candles) if trend_candles else {"timeframes": {}, "alignment": "unknown"}

        # Strict spread gate for scalping
        if spread_points is not None and spread_points > cfg.max_scalp_spread_points:
            return self._no_trade(
                f"Scalp blocked: spread {spread_points:.1f} pts > max scalp spread {cfg.max_scalp_spread_points:.1f} pts",
                ts=last_ts,
                atr=atr,
            )

        # Avoid rollover dead liquidity for scalps
        if session == "rollover":
            return self._no_trade("Scalp blocked: rollover session (thin liquidity / wide spreads)", ts=last_ts, atr=atr)

        ema9 = _ema(closes, 9)[-1] or current_price
        ema21 = _ema(closes, 21)[-1] or current_price
        ema50 = _ema(closes, 50)[-1] or current_price
        rsi7_series = _rsi(closes, 7)
        rsi7 = rsi7_series[-1]
        mom = _momentum_analysis(closes, rsi_period=7)
        action = _price_action(candles)
        vwap_val = _vwap(candles, lookback=48) or current_price
        bb_up, bb_mid, bb_low = _bollinger(closes, 20, 2.0)

        ribbon_bull = ema9 > ema21 > ema50
        ribbon_bear = ema9 < ema21 < ema50
        tf_alignment = mtf.get("alignment", "unknown")

        # Pullback detection: price recently touched/tested EMA21 zone and closed in trend direction
        last_bar = candles[-1]
        prev_bar = candles[-2]
        bull_pullback = (min(last_bar.low, prev_bar.low) <= ema21 + atr * 0.35) and (last_bar.close > ema9) and (last_bar.close >= last_bar.open)
        bear_pullback = (max(last_bar.high, prev_bar.high) >= ema21 - atr * 0.35) and (last_bar.close < ema9) and (last_bar.close <= last_bar.open)

        patterns = set(action.get("patterns", []))
        bull_pa = patterns & {"bullish_pin_bar", "bullish_engulfing", "donchian_breakout_up"}
        bear_pa = patterns & {"bearish_pin_bar", "bearish_engulfing", "donchian_breakdown_down"}

        # Avoid chasing far outside Bollinger Bands
        overextended_up = bb_up[-1] is not None and current_price > bb_up[-1]
        overextended_dn = bb_low[-1] is not None and current_price < bb_low[-1]

        long_score = 0.0
        short_score = 0.0
        long_reasons: list[str] = []
        short_reasons: list[str] = []

        if ribbon_bull:
            long_score += 0.30
            long_reasons.append("ema_ribbon_bullish(9>21>50)")
        elif ribbon_bear:
            short_score += 0.30
            short_reasons.append("ema_ribbon_bearish(9<21<50)")

        if bull_pullback:
            long_score += 0.20
            long_reasons.append("ema21_pullback_bounce")
        if bear_pullback:
            short_score += 0.20
            short_reasons.append("ema21_pullback_rejection")

        if current_price > vwap_val and not overextended_up:
            long_score += 0.15
            long_reasons.append("above_vwap")
        elif current_price < vwap_val and not overextended_dn:
            short_score += 0.15
            short_reasons.append("below_vwap")

        if rsi7 is not None:
            if 48 <= rsi7 <= 72:
                long_score += 0.15
                long_reasons.append(f"rsi7_momentum_up({rsi7:.1f})")
            elif 28 <= rsi7 <= 52:
                short_score += 0.15
                short_reasons.append(f"rsi7_momentum_dn({rsi7:.1f})")

        if mom.get("macd_hist_rising") and mom.get("macd_bullish"):
            long_score += 0.10
            long_reasons.append("macd_accel_up")
        elif (not mom.get("macd_hist_rising")) and mom.get("macd_bearish"):
            short_score += 0.10
            short_reasons.append("macd_accel_dn")

        if bull_pa:
            long_score += 0.15
            long_reasons.append(f"micro_pa({','.join(sorted(bull_pa))})")
        if bear_pa:
            short_score += 0.15
            short_reasons.append(f"micro_pa({','.join(sorted(bear_pa))})")

        if tf_alignment in ("aligned_bullish", "leaning_bullish"):
            long_score += 0.10
            long_reasons.append(f"htf_{tf_alignment}")
        elif tf_alignment in ("aligned_bearish", "leaning_bearish"):
            short_score += 0.10
            short_reasons.append(f"htf_{tf_alignment}")

        direction = TradeDirection.NO_TRADE
        raw_score = 0.0
        reasoning_parts: list[str] = []

        if long_score > short_score and (long_score - short_score) >= 0.25 and not overextended_up:
            direction = TradeDirection.BUY
            raw_score = min(1.0, long_score)
            reasoning_parts.append(f"Scalp LONG: {', '.join(long_reasons)}")
        elif short_score > long_score and (short_score - long_score) >= 0.25 and not overextended_dn:
            direction = TradeDirection.SELL
            raw_score = min(1.0, short_score)
            reasoning_parts.append(f"Scalp SHORT: {', '.join(short_reasons)}")
        else:
            reasoning_parts.append(
                f"No clean scalp edge (long={long_score:.2f}, short={short_score:.2f}, "
                f"session={session}, overext={overextended_up or overextended_dn})"
            )

        confidence = raw_score
        if session == "asia":
            confidence *= 0.85
            reasoning_parts.append("Asia session -- reduced scalp confidence")
        elif session == "london_ny_overlap":
            confidence = min(1.0, confidence * 1.05)

        if vol["regime"] == "extreme":
            confidence *= 0.5
            reasoning_parts.append("Extreme volatility spike -- scalp penalized")
        elif vol["regime"] == "low":
            confidence *= 0.85

        confidence = round(min(1.0, max(0.0, confidence)), 3)
        spread_price = (spread_points * cfg.point) if spread_points is not None else 0.20

        trend_dir = "bullish" if ribbon_bull else ("bearish" if ribbon_bear else "neutral")
        condition = MarketCondition.TRENDING if (ribbon_bull or ribbon_bear) else (MarketCondition.VOLATILE if vol["regime"] == "extreme" else MarketCondition.RANGING)
        market_conditions = MarketConditions(
            condition=condition,
            trend_direction=trend_dir,
            trend_strength=round(max(long_score, short_score), 3),
            support_levels=levels.get("support", []),
            resistance_levels=levels.get("resistance", []),
            key_levels=[round(ema21, 2), round(vwap_val, 2)],
            volatility=vol["atr_pct"],
            session=session,
            spread=spread_points or 0.0,
            timestamp=last_ts,
        )

        entry_price: float | None = None
        stop_loss: float | None = None
        take_profit: float | None = None
        invalidation = ""

        if direction in (TradeDirection.BUY, TradeDirection.SELL):
            px_digits = max(0, int(cfg.digits))
            entry_price = round((live_ask if live_ask is not None else current_price) if direction == TradeDirection.BUY else (live_bid if live_bid is not None else current_price), px_digits)
            # Spread floor prevents getting clipped by bid/ask noise
            min_stop = max(spread_price * cfg.scalp_min_stop_spread_mult, cfg.point * 50.0)
            sl_distance = max(atr * cfg.atr_sl_multiplier, min_stop)
            target_rr = max(cfg.min_risk_reward, cfg.atr_tp_multiplier / cfg.atr_sl_multiplier)

            if direction == TradeDirection.BUY:
                stop_loss = round(entry_price - sl_distance, px_digits)
                take_profit = round(entry_price + sl_distance * target_rr, px_digits)
                invalidation = f"Price breaks below {stop_loss:.{px_digits}f}, EMA9 crosses under EMA21, or max hold exceeded"
            else:
                stop_loss = round(entry_price + sl_distance, px_digits)
                take_profit = round(entry_price - sl_distance * target_rr, px_digits)
                invalidation = f"Price breaks above {stop_loss:.{px_digits}f}, EMA9 crosses over EMA21, or max hold exceeded"

            if confidence < cfg.min_confidence:
                direction = TradeDirection.NO_TRADE
                reasoning_parts.append(f"Scalp confidence {confidence:.2f} < minimum {cfg.min_confidence:.2f}")

        return TradeSignal(
            signal_id=f"sc-{uuid.uuid4().hex[:12]}",
            symbol=cfg.symbol,
            direction=direction,
            entry_price=entry_price if direction != TradeDirection.NO_TRADE else None,
            stop_loss=stop_loss if direction != TradeDirection.NO_TRADE else None,
            take_profit=take_profit if direction != TradeDirection.NO_TRADE else None,
            confidence=confidence,
            reasoning="; ".join(reasoning_parts),
            evidence=(long_reasons if direction == TradeDirection.BUY else short_reasons),
            market_conditions=market_conditions,
            timeframe_alignment=mtf,
            technical_score=round(raw_score, 3),
            setup_type=SetupType.SCALP,
            timeframe=cfg.entry_timeframe,
            invalidation=invalidation if direction != TradeDirection.NO_TRADE else "",
            atr=round(atr, 4),
            timestamp=last_ts,
        )
