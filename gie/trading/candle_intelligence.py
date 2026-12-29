"""Deterministic, book-based XAUUSD candle and market-structure intelligence.

Implements the trend + key level + completed candle-signal methodology.
Only completed MT5 candles are considered. Pattern observations are distinct
from executable candidates. Confluence is a rule score, never a win probability.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any

from .strategy_brain import SECONDS, SIGNAL_MAX_AGE_SECONDS

ENTRY_TIMEFRAMES = ("M5", "M15", "H1")
MAX_CANDIDATES = 90
STRUCTURE_LOOKBACK_BARS = 720

CANDLE_STRATEGY_CATALOG: dict[str, dict[str, str]] = {
    f"{prefix}_{timeframe}": {
        "id": f"{prefix}_{timeframe}",
        "name": name,
        "status": "active",
        "tf": timeframe,
    }
    for prefix, name in (
        ("CB01_PIN_BAR", "Book method: pin-bar rejection at support/resistance"),
        ("CB02_ENGULFING", "Book method: engulfing reversal/continuation at a key level"),
        ("CB03_INSIDE_FALSE_BREAK", "Book method: inside-bar false-breakout rejection"),
        ("CB04_INSIDE_BREAKOUT", "Book method: inside-bar directional breakout"),
        ("CB05_TWEEZER_REVERSAL", "Book method: tweezer-top/bottom reversal at a key level"),
        ("CB06_STAR_REVERSAL", "Book method: morning-star/evening-star reversal"),
        ("CB07_HARAMI_REVERSAL", "Book method: harami reversal at a key level"),
        ("CB08_RANGE_FALSE_BREAK", "Book method: range-boundary false-breakout rejection"),
        ("CB09_DOJI_CONFIRMATION", "Book method: confirmed doji reversal at a key level"),
        ("CB10_OUTSIDE_BAR", "Book method: outside-bar reversal/continuation at a key level"),
        ("CB11_RANGE_BREAKOUT", "Book method: completed 20-bar range breakout with trend confirmation"),
    )
    for timeframe in ENTRY_TIMEFRAMES
}

_TF_MAX_AGE = {
    "M5": 2 * SECONDS["M5"] + 90,
    "M15": 2 * SECONDS["M15"] + 90,
    "H1": 2 * SECONDS["H1"] + 90,
    "H4": 2 * SECONDS["H4"] + 90,
    "D1": 5 * SECONDS["D1"] + 90,
}


def _utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _value(row: Any, key: str, fallback: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, fallback)
    return getattr(row, key, fallback)


def _completed_bars(rows: list[Any] | None, timeframe: str, now: datetime) -> list[dict[str, Any]]:
    """Validate OHLCV, discard the forming candle, sort and reject stale data."""
    seconds = SECONDS[timeframe]
    parsed: list[dict[str, Any]] = []
    for row in rows or []:
        stamp = _utc(_value(row, "timestamp", _value(row, "time")))
        if stamp is None or stamp + timedelta(seconds=seconds) > now:
            continue
        values = {key: _number(_value(row, key)) for key in ("open", "high", "low", "close")}
        if any(value is None or value <= 0 for value in values.values()):
            continue
        volume = _number(_value(row, "volume", 0.0))
        bar = {"time": stamp, **values, "volume": max(0.0, volume or 0.0)}
        if (
            bar["high"] < max(bar["open"], bar["close"])
            or bar["low"] > min(bar["open"], bar["close"])
            or bar["low"] > bar["high"]
        ):
            continue
        parsed.append(bar)
    parsed.sort(key=lambda item: item["time"])
    deduplicated: list[dict[str, Any]] = []
    for bar in parsed:
        if deduplicated and bar["time"] == deduplicated[-1]["time"]:
            deduplicated[-1] = bar
        else:
            deduplicated.append(bar)
    if deduplicated and (now - deduplicated[-1]["time"]).total_seconds() > _TF_MAX_AGE[timeframe]:
        return []
    return deduplicated


def _ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    current = values[0]
    for value in values[1:]:
        current = alpha * value + (1.0 - alpha) * current
    return current


def _atr(bars: list[dict[str, Any]], period: int = 14) -> float | None:
    if len(bars) < period + 1:
        return None
    ranges: list[float] = []
    for index in range(1, len(bars)):
        bar = bars[index]
        previous_close = bars[index - 1]["close"]
        ranges.append(max(
            bar["high"] - bar["low"],
            abs(bar["high"] - previous_close),
            abs(bar["low"] - previous_close),
        ))
    return sum(ranges[-period:]) / period if len(ranges) >= period else None


def _candle_shape(bar: dict[str, Any]) -> dict[str, float | str]:
    total = max(bar["high"] - bar["low"], 1e-12)
    body = abs(bar["close"] - bar["open"])
    upper = bar["high"] - max(bar["open"], bar["close"])
    lower = min(bar["open"], bar["close"]) - bar["low"]
    return {
        "range": total,
        "body": body,
        "body_fraction": body / total,
        "upper_wick": upper,
        "lower_wick": lower,
        "close_position": (bar["close"] - bar["low"]) / total,
        "direction": "bullish" if bar["close"] > bar["open"] else (
            "bearish" if bar["close"] < bar["open"] else "neutral"
        ),
    }


def _patterns(bars: list[dict[str, Any]], atr: float | None) -> list[dict[str, Any]]:
    """Recognise formations on closed bars; these observations are not orders."""
    if len(bars) < 3:
        return []
    current, previous, older = bars[-1], bars[-2], bars[-3]
    shape, prior_shape = _candle_shape(current), _candle_shape(previous)
    body, total = float(shape["body"]), float(shape["range"])
    upper, lower = float(shape["upper_wick"]), float(shape["lower_wick"])
    bullish = current["close"] > current["open"]
    bearish = current["close"] < current["open"]
    previous_bull = previous["close"] > previous["open"]
    previous_bear = previous["close"] < previous["open"]
    found: list[dict[str, Any]] = []

    if lower >= max(body * 2.0, total * 0.48) and upper <= total * 0.24 and float(shape["close_position"]) >= 0.62:
        found.append({"name": "bullish_pin_bar", "family": "pin_bar", "direction": "bullish",
                      "strength": min(1.0, lower / total), "description": "Long lower wick; buyers recovered the completed candle."})
    if upper >= max(body * 2.0, total * 0.48) and lower <= total * 0.24 and float(shape["close_position"]) <= 0.38:
        found.append({"name": "bearish_pin_bar", "family": "pin_bar", "direction": "bearish",
                      "strength": min(1.0, upper / total), "description": "Long upper wick; sellers rejected higher prices."})

    previous_top, previous_bottom = max(previous["open"], previous["close"]), min(previous["open"], previous["close"])
    current_top, current_bottom = max(current["open"], current["close"]), min(current["open"], current["close"])
    previous_body = max(float(prior_shape["body"]), 1e-12)
    if previous_bear and bullish and current_top >= previous_top and current_bottom <= previous_bottom:
        found.append({"name": "bullish_engulfing", "family": "engulfing", "direction": "bullish",
                      "strength": min(1.0, body / previous_body), "description": "Bullish real body engulfs the prior bearish real body."})
    if previous_bull and bearish and current_top >= previous_top and current_bottom <= previous_bottom:
        found.append({"name": "bearish_engulfing", "family": "engulfing", "direction": "bearish",
                      "strength": min(1.0, body / previous_body), "description": "Bearish real body engulfs the prior bullish real body."})

    # A doji is not directional on its own. Only the next completed candle
    # crossing the doji's midpoint creates a directional confirmation signal.
    if float(prior_shape["body_fraction"]) <= 0.10:
        previous_range = max(previous["high"] - previous["low"], 1e-12)
        previous_upper = previous["high"] - max(previous["open"], previous["close"])
        previous_lower = min(previous["open"], previous["close"]) - previous["low"]
        midpoint = (previous["high"] + previous["low"]) / 2.0
        doji_name = (
            "dragonfly_doji" if previous_lower / previous_range >= 0.60
            and previous_upper / previous_range <= 0.15 else
            "gravestone_doji" if previous_upper / previous_range >= 0.60
            and previous_lower / previous_range <= 0.15 else
            "doji"
        )
        if bullish and current["close"] > midpoint:
            found.append({
                "name": f"{doji_name}_bullish_confirmation",
                "family": "doji_confirmation", "direction": "bullish",
                "strength": min(1.0, (current["close"] - midpoint) / max(total, 1e-12)),
                "description": f"A completed bullish candle closed above the midpoint of the preceding {doji_name}; confirmation is distinct from the doji itself.",
            })
        elif bearish and current["close"] < midpoint:
            found.append({
                "name": f"{doji_name}_bearish_confirmation",
                "family": "doji_confirmation", "direction": "bearish",
                "strength": min(1.0, (midpoint - current["close"]) / max(total, 1e-12)),
                "description": f"A completed bearish candle closed below the midpoint of the preceding {doji_name}; confirmation is distinct from the doji itself.",
            })

    if current["high"] < previous["high"] and current["low"] > previous["low"]:
        found.append({"name": "inside_bar", "family": "inside_bar", "direction": "neutral",
                      "strength": 1.0 - total / max(previous["high"] - previous["low"], 1e-12),
                      "mother_high": previous["high"], "mother_low": previous["low"],
                      "description": "Current range is contained inside the preceding mother bar."})

    # Inside-bar false-breakout: the middle candle is the inside bar and the
    # latest completed candle sweeps a mother-bar boundary before closing back
    # within that boundary. This is different from merely spotting compression.
    previous_is_inside = (
        previous["high"] < older["high"] and previous["low"] > older["low"]
    )
    if previous_is_inside and current["close"] > older["high"]:
        found.append({"name": "inside_bar_breakout_up", "family": "inside_bar_breakout",
                      "direction": "bullish", "strength": 0.9,
                      "mother_high": older["high"], "mother_low": older["low"],
                      "description": "Completed candle closed above the mother-bar high after an inside-bar compression."})
    if previous_is_inside and current["close"] < older["low"]:
        found.append({"name": "inside_bar_breakout_down", "family": "inside_bar_breakout",
                      "direction": "bearish", "strength": 0.9,
                      "mother_high": older["high"], "mother_low": older["low"],
                      "description": "Completed candle closed below the mother-bar low after an inside-bar compression."})
    if (
        previous_is_inside
        and current["low"] < older["low"]
        and older["low"] < current["close"] <= older["high"]
    ):
        found.append({"name": "inside_bar_false_break_down", "family": "inside_false_break",
                      "direction": "bullish", "strength": 0.9,
                      "level": older["low"], "mother_high": older["high"], "mother_low": older["low"],
                      "description": "The inside-bar setup swept below the mother-bar low and closed back inside the full mother-bar range."})
    if (
        previous_is_inside
        and current["high"] > older["high"]
        and older["low"] <= current["close"] < older["high"]
    ):
        found.append({"name": "inside_bar_false_break_up", "family": "inside_false_break",
                      "direction": "bearish", "strength": 0.9,
                      "level": older["high"], "mother_high": older["high"], "mother_low": older["low"],
                      "description": "The inside-bar setup swept above the mother-bar high and closed back inside the full mother-bar range."})

    tolerance = max((atr or total) * 0.12, total * 0.04)
    if abs(current["high"] - previous["high"]) <= tolerance and bearish and previous_bull:
        found.append({"name": "tweezer_top", "family": "two_candle_reversal", "direction": "bearish",
                      "strength": 0.7, "description": "Two nearby highs followed by a bearish close."})
    if abs(current["low"] - previous["low"]) <= tolerance and bullish and previous_bear:
        found.append({"name": "tweezer_bottom", "family": "two_candle_reversal", "direction": "bullish",
                      "strength": 0.7, "description": "Two nearby lows followed by a bullish close."})

    if float(shape["body_fraction"]) <= 0.10:
        found.append({"name": "doji", "family": "indecision", "direction": "neutral",
                      "strength": 1.0 - float(shape["body_fraction"]) / 0.10,
                      "description": "Open and close are close relative to range; indecision, not direction by itself."})
        if lower / total >= 0.60 and upper / total <= 0.15:
            found.append({"name": "dragonfly_doji", "family": "indecision", "direction": "neutral",
                          "strength": lower / total, "description": "Doji with pronounced lower-wick rejection; requires confirmation."})
        if upper / total >= 0.60 and lower / total <= 0.15:
            found.append({"name": "gravestone_doji", "family": "indecision", "direction": "neutral",
                          "strength": upper / total, "description": "Doji with pronounced upper-wick rejection; requires confirmation."})

    if current["high"] > previous["high"] and current["low"] < previous["low"]:
        outside_direction = "bullish" if float(shape["close_position"]) >= 0.70 else (
            "bearish" if float(shape["close_position"]) <= 0.30 else "neutral"
        )
        found.append({"name": "outside_bar", "family": "outside_bar", "direction": outside_direction,
                      "strength": abs(float(shape["close_position"]) - 0.5) * 2.0,
                      "description": "Current completed range engulfs the preceding candle range."})

    # A close beyond the preceding 20-bar range is recorded as a confirmed
    # breakout observation; execution still requires trend/level context.
    breakout_window = bars[-21:-1]
    if len(breakout_window) >= 10:
        prior_high = max(item["high"] for item in breakout_window)
        prior_low = min(item["low"] for item in breakout_window)
        if current["close"] > prior_high:
            found.append({"name": "range_breakout_up", "family": "range_breakout", "direction": "bullish",
                          "strength": min(1.0, (current["close"] - prior_high) / max(total, 1e-12)),
                          "description": "Completed candle closed above the preceding 20-bar range."})
        elif current["close"] < prior_low:
            found.append({"name": "range_breakout_down", "family": "range_breakout", "direction": "bearish",
                          "strength": min(1.0, (prior_low - current["close"]) / max(total, 1e-12)),
                          "description": "Completed candle closed below the preceding 20-bar range."})

    # Recent directional sequence and body contraction are observations used
    # to describe momentum/exhaustion, never standalone entry authorization.
    recent = bars[-5:]
    bullish_run = 0
    bearish_run = 0
    for item in reversed(recent):
        if item["close"] > item["open"] and bearish_run == 0:
            bullish_run += 1
        elif item["close"] < item["open"] and bullish_run == 0:
            bearish_run += 1
        else:
            break
    if bullish_run >= 3:
        found.append({"name": "bullish_candle_sequence", "family": "momentum_sequence", "direction": "bullish",
                      "strength": min(1.0, bullish_run / 5.0),
                      "description": f"{bullish_run} consecutive bullish completed candles; assess extension/exhaustion before entry."})
    if bearish_run >= 3:
        found.append({"name": "bearish_candle_sequence", "family": "momentum_sequence", "direction": "bearish",
                      "strength": min(1.0, bearish_run / 5.0),
                      "description": f"{bearish_run} consecutive bearish completed candles; assess extension/exhaustion before entry."})

    first_mid = (older["open"] + older["close"]) / 2.0
    middle_small = float(prior_shape["body_fraction"]) <= 0.35
    if older["close"] < older["open"] and middle_small and bullish and current["close"] > first_mid:
        found.append({"name": "morning_star", "family": "three_candle_reversal", "direction": "bullish",
                      "strength": 0.8, "description": "Bearish candle, small middle candle, then bullish close above the first-body midpoint."})
    if older["close"] > older["open"] and middle_small and bearish and current["close"] < first_mid:
        found.append({"name": "evening_star", "family": "three_candle_reversal", "direction": "bearish",
                      "strength": 0.8, "description": "Bullish candle, small middle candle, then bearish close below the first-body midpoint."})

    if current_top <= previous_top and current_bottom >= previous_bottom and float(shape["body_fraction"]) < float(prior_shape["body_fraction"]):
        harami_direction = "bullish" if previous_bear else "bearish" if previous_bull else "neutral"
        found.append({"name": "harami", "family": "harami", "direction": harami_direction,
                      "strength": 0.65, "description": "Smaller real body contained inside the preceding real body; requires context."})

    prior_window = bars[-13:-1]
    if len(prior_window) >= 6:
        range_high = max(item["high"] for item in prior_window)
        range_low = min(item["low"] for item in prior_window)
        if range_low <= current["close"] < range_high and current["high"] > range_high:
            found.append({"name": "false_breakout_above_range", "family": "false_breakout", "direction": "bearish",
                          "strength": 0.9, "level": range_high, "range_high": range_high, "range_low": range_low,
                          "description": "Price traded above the prior range high but the completed candle closed back inside the full prior range."})
        if range_low < current["close"] <= range_high and current["low"] < range_low:
            found.append({"name": "false_breakout_below_range", "family": "false_breakout", "direction": "bullish",
                          "strength": 0.9, "level": range_low, "range_high": range_high, "range_low": range_low,
                          "description": "Price traded below the prior range low but the completed candle closed back inside the full prior range."})
    return found


def _swing_points(bars: list[dict[str, Any]], left: int = 2, right: int = 2) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    highs: list[dict[str, Any]] = []
    lows: list[dict[str, Any]] = []
    for index in range(left, len(bars) - right):
        current = bars[index]
        neighbours = bars[index-left:index] + bars[index+1:index+right+1]
        if all(current["high"] >= item["high"] for item in neighbours):
            highs.append({"price": current["high"], "time": current["time"]})
        if all(current["low"] <= item["low"] for item in neighbours):
            lows.append({"price": current["low"], "time": current["time"]})
    return highs, lows


def _cluster_levels(points: list[dict[str, Any]], tolerance: float) -> list[dict[str, Any]]:
    clusters: list[dict[str, Any]] = []
    for point in points:
        match = next((item for item in clusters if abs(item["price"] - point["price"]) <= tolerance), None)
        if match is None:
            clusters.append({"price": float(point["price"]), "touches": 1, "last_touch": point["time"]})
        else:
            count = int(match["touches"])
            match["price"] = (float(match["price"]) * count + float(point["price"])) / (count + 1)
            match["touches"] = count + 1
            match["last_touch"] = max(match["last_touch"], point["time"])
    return sorted(clusters, key=lambda item: (int(item["touches"]), item["last_touch"]), reverse=True)


def _market_context(bars: list[dict[str, Any]], timeframe: str) -> dict[str, Any]:
    if len(bars) < 30:
        return {"timeframe": timeframe, "status": "insufficient_data", "bars": len(bars),
                "required": 30, "trend": "unknown", "regime": "unknown", "patterns": []}
    closes = [item["close"] for item in bars]
    current = bars[-1]
    atr = _atr(bars)
    safe_atr = max(atr or current["high"] - current["low"], 1e-8)
    # Use the full validated broker history for structural pivots. The recent
    # 20-bar window below remains the local regime/range measure.
    structural_bars = bars[-STRUCTURE_LOOKBACK_BARS:]
    swing_highs, swing_lows = _swing_points(structural_bars)
    highs, lows = [x["price"] for x in swing_highs[-2:]], [x["price"] for x in swing_lows[-2:]]
    hh = len(highs) == 2 and highs[-1] > highs[-2] + 0.10 * safe_atr
    lh = len(highs) == 2 and highs[-1] < highs[-2] - 0.10 * safe_atr
    hl = len(lows) == 2 and lows[-1] > lows[-2] + 0.10 * safe_atr
    ll = len(lows) == 2 and lows[-1] < lows[-2] - 0.10 * safe_atr
    ema20, ema50 = _ema(closes[-80:], 20), _ema(closes[-120:], 50)
    ema20_prior = _ema(closes[-81:-1], 20) if len(closes) > 80 else None
    ema_slope = (ema20 - ema20_prior) / safe_atr if ema20 is not None and ema20_prior is not None else 0.0
    changes = [abs(closes[i] - closes[i-1]) for i in range(max(1, len(closes)-20), len(closes))]
    path = sum(changes)
    efficiency = abs(closes[-1] - closes[-21]) / path if len(closes) >= 21 and path > 0 else 0.0

    if hh and hl:
        structure, trend = "bullish_hh_hl", "bullish"
    elif lh and ll:
        structure, trend = "bearish_lh_ll", "bearish"
    elif ema20 is not None and ema50 is not None and ema20 > ema50 and ema_slope > 0.08:
        structure, trend = "bullish_ema_slope", "bullish"
    elif ema20 is not None and ema50 is not None and ema20 < ema50 and ema_slope < -0.08:
        structure, trend = "bearish_ema_slope", "bearish"
    else:
        structure, trend = "mixed_or_unconfirmed", "neutral"

    recent_high = max(item["high"] for item in bars[-20:])
    recent_low = min(item["low"] for item in bars[-20:])
    width = max(recent_high - recent_low, safe_atr)
    position = (current["close"] - recent_low) / width
    if efficiency < 0.20 and 0.15 <= position <= 0.85:
        regime = "choppy"
    elif trend != "neutral" and efficiency >= 0.30:
        regime = "trending"
    elif efficiency < 0.28:
        regime = "ranging"
    else:
        regime = "transitional"

    all_highs, all_lows = swing_highs, swing_lows
    resistance_levels = _cluster_levels(all_highs, safe_atr * 0.22)
    support_levels = _cluster_levels(all_lows, safe_atr * 0.22)
    below = [item for item in support_levels if item["price"] <= current["close"]]
    above = [item for item in resistance_levels if item["price"] >= current["close"]]
    support = max(below, key=lambda item: item["price"]) if below else None
    resistance = min(above, key=lambda item: item["price"]) if above else None
    support_distance = current["close"] - support["price"] if support else None
    resistance_distance = resistance["price"] - current["close"] if resistance else None
    location, nearest = "mid_range", None
    if support_distance is not None and support_distance <= 0.65 * safe_atr:
        location, nearest = "support", support_distance
    if resistance_distance is not None and resistance_distance <= 0.65 * safe_atr and (nearest is None or resistance_distance < nearest):
        location, nearest = "resistance", resistance_distance

    phase, pullback_fraction, impulse_size = "unclear", None, None
    if trend == "bullish" and all_highs and all_lows:
        swing_high = all_highs[-1]["price"]
        prior_lows = [item for item in all_lows if item["time"] < all_highs[-1]["time"]]
        if prior_lows:
            impulse_size = swing_high - prior_lows[-1]["price"]
            if impulse_size > safe_atr:
                pullback_fraction = max(0.0, min(2.0, (swing_high - current["close"]) / impulse_size))
                phase = "impulse" if current["close"] >= swing_high - 0.15 * impulse_size else "retracement"
    elif trend == "bearish" and all_lows and all_highs:
        swing_low = all_lows[-1]["price"]
        prior_highs = [item for item in all_highs if item["time"] < all_lows[-1]["time"]]
        if prior_highs:
            impulse_size = prior_highs[-1]["price"] - swing_low
            if impulse_size > safe_atr:
                pullback_fraction = max(0.0, min(2.0, (current["close"] - swing_low) / impulse_size))
                phase = "impulse" if current["close"] <= swing_low + 0.15 * impulse_size else "retracement"

    # Book-style trendline confluence from the last two confirmed swing
    # lows in an uptrend or swing highs in a downtrend. Pivots are only used
    # after their right-hand confirmation bars have closed.
    trendline = {"status": "unavailable"}
    if trend == "bullish" and len(all_lows) >= 2:
        first, second = all_lows[-2:]
        elapsed = max((second["time"] - first["time"]).total_seconds(), 1.0)
        slope = (second["price"] - first["price"]) / elapsed
        projected = second["price"] + slope * max(0.0, (current["time"] - second["time"]).total_seconds())
        distance = current["close"] - projected
        trendline = {
            "status": "ready", "role": "support", "price": round(projected, 5),
            "slope_per_hour": round(slope * 3600.0, 6),
            "distance_atr": round(distance / safe_atr, 4),
            "near": bool(slope > 0 and -0.15 <= distance / safe_atr <= 0.35),
        }
    elif trend == "bearish" and len(all_highs) >= 2:
        first, second = all_highs[-2:]
        elapsed = max((second["time"] - first["time"]).total_seconds(), 1.0)
        slope = (second["price"] - first["price"]) / elapsed
        projected = second["price"] + slope * max(0.0, (current["time"] - second["time"]).total_seconds())
        distance = projected - current["close"]
        trendline = {
            "status": "ready", "role": "resistance", "price": round(projected, 5),
            "slope_per_hour": round(slope * 3600.0, 6),
            "distance_atr": round(distance / safe_atr, 4),
            "near": bool(slope < 0 and -0.15 <= distance / safe_atr <= 0.35),
        }

    # Fibonacci retracement levels are measured from the most recent confirmed
    # impulse swing pair. They are confluence references, not exact reversal
    # prices or standalone trade signals.
    fibonacci = {"status": "unavailable", "levels": {}, "nearest": None, "near": False}
    impulse_high = impulse_low = None
    if trend == "bullish" and all_highs:
        impulse_high = all_highs[-1]
        eligible_lows = [item for item in all_lows if item["time"] < impulse_high["time"]]
        if eligible_lows:
            impulse_low = eligible_lows[-1]
    elif trend == "bearish" and all_lows:
        impulse_low = all_lows[-1]
        eligible_highs = [item for item in all_highs if item["time"] < impulse_low["time"]]
        if eligible_highs:
            impulse_high = eligible_highs[-1]
    if impulse_high is not None and impulse_low is not None:
        impulse_range = float(impulse_high["price"] - impulse_low["price"])
        if impulse_range > safe_atr:
            ratios = (0.382, 0.5, 0.618, 0.786)
            levels = {
                f"{ratio:.3f}": round(
                    float(impulse_high["price"] - impulse_range * ratio)
                    if trend == "bullish"
                    else float(impulse_low["price"] + impulse_range * ratio),
                    5,
                )
                for ratio in ratios
            }
            nearest_ratio, nearest_price = min(
                levels.items(), key=lambda item: abs(float(item[1]) - current["close"])
            )
            nearest_distance = abs(float(nearest_price) - current["close"])
            fibonacci = {
                "status": "ready", "direction": trend,
                "impulse_low": round(float(impulse_low["price"]), 5),
                "impulse_high": round(float(impulse_high["price"]), 5),
                "levels": levels, "nearest": {"ratio": nearest_ratio, "price": nearest_price,
                                               "distance_atr": round(nearest_distance / safe_atr, 4)},
                "near": bool(nearest_distance <= 0.20 * safe_atr),
            }

    demand_zone = {
        "low": round(float(support["price"]) - 0.22 * safe_atr, 5),
        "high": round(float(support["price"]) + 0.22 * safe_atr, 5),
        "basis": "confirmed swing-low cluster",
        "touches": int(support["touches"]),
    } if support else None
    supply_zone = {
        "low": round(float(resistance["price"]) - 0.22 * safe_atr, 5),
        "high": round(float(resistance["price"]) + 0.22 * safe_atr, 5),
        "basis": "confirmed swing-high cluster",
        "touches": int(resistance["touches"]),
    } if resistance else None
    sequence = {
        "last_5_bullish": sum(1 for item in bars[-5:] if item["close"] > item["open"]),
        "last_5_bearish": sum(1 for item in bars[-5:] if item["close"] < item["open"]),
    }
    patterns = _patterns(bars, atr)
    return {
        "timeframe": timeframe, "status": "ready", "bars": len(bars),
        "last_completed_at": current["time"].isoformat(), "last_close": round(current["close"], 5),
        "atr14": round(safe_atr, 5), "trend": trend,
        "trend_strength": round(max(0.0, min(1.0, efficiency)), 4),
        "structure": structure, "regime": regime, "phase": phase,
        "pullback_fraction": round(pullback_fraction, 4) if pullback_fraction is not None else None,
        "impulse_size": round(impulse_size, 5) if impulse_size is not None else None,
        "ema20": round(ema20, 5) if ema20 is not None else None,
        "ema50": round(ema50, 5) if ema50 is not None else None,
        "support": {"price": round(support["price"], 5), "touches": int(support["touches"]),
                    "distance_atr": round(support_distance/safe_atr, 4)} if support else None,
        "resistance": {"price": round(resistance["price"], 5), "touches": int(resistance["touches"]),
                       "distance_atr": round(resistance_distance/safe_atr, 4)} if resistance else None,
        "location": location, "patterns": patterns,
        "trendline": trendline,
        "fibonacci": fibonacci,
        "demand_zone": demand_zone,
        "supply_zone": supply_zone,
        "candle_sequence": sequence,
        "candle": {key: round(float(value), 5) if isinstance(value, (int, float)) else value
                   for key, value in _candle_shape(current).items()},
    }


def _aligned_context(contexts: dict[str, dict[str, Any]], timeframe: str, direction: str) -> tuple[bool, str]:
    higher = ("D1", "H4", "H1") if timeframe == "M5" else ("D1", "H4")
    known = [contexts[tf]["trend"] for tf in higher
             if tf in contexts and contexts[tf].get("status") == "ready"]
    same = sum(1 for item in known if item == direction)
    opposing = sum(1 for item in known if item not in (direction, "neutral"))
    if same >= 1 and opposing == 0:
        return True, f"Higher-timeframe context supports {direction} ({', '.join(known)})."
    if same >= 2 and opposing <= 1:
        return True, f"Majority higher-timeframe context supports {direction} ({', '.join(known)})."
    return False, f"Higher-timeframe context does not confirm {direction} ({', '.join(known)})."


def _candidate_for(
    context: dict[str, Any],
    timeframe: str,
    contexts: dict[str, dict[str, Any]],
    diagnostics: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate every recognised pattern and retain an auditable decision."""
    evaluations = diagnostics if diagnostics is not None else []
    if context.get("status") != "ready":
        return []
    patterns = context.get("patterns", [])
    atr, close = float(context.get("atr14") or 0.0), float(context.get("last_close") or 0.0)
    if not patterns:
        return []
    if atr <= 0 or close <= 0:
        for pattern in patterns:
            evaluations.append({
                "timeframe": timeframe, "pattern": pattern.get("name"),
                "family": pattern.get("family"), "direction": pattern.get("direction"),
                "state": "REJECTED", "reason_code": "INVALID_MARKET_METRICS",
                "reason": "ATR or latest completed close is unavailable or invalid.",
            })
        return []

    support, resistance = context.get("support"), context.get("resistance")
    source_at = _utc(context.get("last_completed_at"))
    if source_at is None:
        return []
    accepted: list[dict[str, Any]] = []
    prefixes = {
        "pin_bar": ("CB01_PIN_BAR", "Book method: pin-bar rejection at support/resistance"),
        "engulfing": ("CB02_ENGULFING", "Book method: engulfing reversal/continuation at a key level"),
        "inside_false_break": ("CB03_INSIDE_FALSE_BREAK", "Book method: inside-bar false-breakout rejection"),
        "inside_bar_breakout": ("CB04_INSIDE_BREAKOUT", "Book method: inside-bar directional breakout"),
        "two_candle_reversal": ("CB05_TWEEZER_REVERSAL", "Book method: tweezer-top/bottom reversal at a key level"),
        "three_candle_reversal": ("CB06_STAR_REVERSAL", "Book method: morning-star/evening-star reversal"),
        "harami": ("CB07_HARAMI_REVERSAL", "Book method: harami reversal at a key level"),
        "false_breakout": ("CB08_RANGE_FALSE_BREAK", "Book method: range-boundary false-breakout rejection"),
        "doji_confirmation": ("CB09_DOJI_CONFIRMATION", "Book method: confirmed doji reversal at a key level"),
        "outside_bar": ("CB10_OUTSIDE_BAR", "Book method: outside-bar reversal/continuation at a key level"),
        "range_breakout": ("CB11_RANGE_BREAKOUT", "Book method: completed 20-bar range breakout with trend confirmation"),
    }

    def record(pattern: dict[str, Any], state: str, reason_code: str, reason: str,
               **extra: Any) -> None:
        evaluations.append({
            "timeframe": timeframe,
            "source_bar_at": source_at.isoformat(),
            "pattern": pattern.get("name"),
            "family": pattern.get("family"),
            "direction": pattern.get("direction"),
            "state": state,
            "reason_code": reason_code,
            "reason": reason,
            **extra,
        })

    for pattern in patterns:
        family = str(pattern.get("family") or "")
        direction = str(pattern.get("direction") or "")
        name = str(pattern.get("name") or "unknown_pattern")

        # An inside bar is a valid compression observation, not a directional
        # order signal. Keep it ARMED with both mother-bar breakout levels.
        if family == "inside_bar":
            record(
                pattern, "ARMED", "WAITING_FOR_MOTHER_BAR_BREAK",
                "Inside-bar compression detected; waiting for a completed close beyond the mother-bar high or low.",
                trigger_up=pattern.get("mother_high"),
                trigger_down=pattern.get("mother_low"),
            )
            continue
        if family == "momentum_sequence":
            record(
                pattern, "ARMED", "WAITING_FOR_PULLBACK_OR_LEVEL",
                "A directional candle sequence is present; waiting for a pullback, key-level interaction or a separate completed entry pattern.",
            )
            continue
        if family == "indecision" or (
            family == "outside_bar" and direction not in {"bullish", "bearish"}
        ):
            record(
                pattern, "ARMED", "WAITING_FOR_DIRECTIONAL_CONFIRMATION",
                "The observed candle is non-directional; waiting for a completed confirmation candle before evaluating an entry.",
            )
            continue
        if direction not in {"bullish", "bearish"}:
            record(
                pattern, "REJECTED", "NON_DIRECTIONAL_PATTERN",
                "The recognised formation is non-directional and needs a separate completed confirmation candle.",
            )
            continue

        definition = prefixes.get(family)
        if definition is None:
            record(
                pattern, "REJECTED", "PATTERN_NOT_ENTRY_MAPPED",
                "The formation is recognised for observation but has no directional entry rule in the active book catalogue.",
            )
            continue

        trendline = context.get("trendline", {})
        fibonacci = context.get("fibonacci", {})
        trendline_rejection = bool(
            isinstance(trendline, dict) and trendline.get("near")
            and trendline.get("role") == ("support" if direction == "bullish" else "resistance")
        )
        fibonacci_retracement = bool(
            isinstance(fibonacci, dict) and fibonacci.get("near")
            and fibonacci.get("direction") == direction
        )
        # A sweep-and-close-back-inside formation proves its own local range
        # boundary interaction; it does not need a second pivot-cluster test.
        pattern_boundary = family in {"inside_false_break", "false_breakout"}
        at_level = (
            (direction == "bullish" and context.get("location") == "support")
            or (direction == "bearish" and context.get("location") == "resistance")
            or trendline_rejection or fibonacci_retracement or pattern_boundary
        )
        continuation = (
            family == "engulfing" and context.get("phase") == "retracement"
            and context.get("trend") == direction
            and context.get("pullback_fraction") is not None
            and 0.15 <= float(context["pullback_fraction"]) <= 0.70
        )
        directional_breakout = (
            family in {"inside_bar_breakout", "range_breakout"}
            and context.get("trend") == direction
        )

        if context.get("regime") == "choppy" and not (at_level or directional_breakout):
            record(
                pattern, "REJECTED", "CHOPPY_MID_RANGE",
                "The formation is inside a choppy range rather than at a confirmed range boundary; boundary reversals remain eligible.",
            )
            continue
        if not at_level and not continuation and not directional_breakout:
            record(
                pattern, "REJECTED", "NO_KEY_LEVEL",
                "The completed formation is not at support, resistance, a confirmed trendline/Fibonacci confluence, or a qualifying trend continuation.",
            )
            continue

        aligned, alignment_reason = _aligned_context(contexts, timeframe, direction)
        reversal = at_level and context.get("trend") not in (direction, "neutral")
        major = [
            contexts[tf]["trend"] for tf in ("D1", "H4")
            if tf in contexts and contexts[tf].get("status") == "ready"
        ]
        major_all_opposing = bool(major) and all(
            item not in ("neutral", direction) for item in major
        )
        range_boundary_reversal = (
            at_level and context.get("regime") in {"ranging", "choppy"}
            and not major_all_opposing
        )
        if not aligned and not (reversal and at_level) and not range_boundary_reversal:
            record(
                pattern, "REJECTED", "HTF_CONFLICT",
                f"Higher-timeframe context does not confirm {direction}; {alignment_reason}",
            )
            continue
        if reversal and major_all_opposing:
            record(
                pattern, "ARMED", "HTF_COUNTERTREND_CONFIRMATION",
                f"The completed reversal candle is at a key level, but both major timeframes still oppose it ({', '.join(major)}). Keep it visible as a countertrend watch; do not authorize an entry until higher-timeframe context changes.",
                higher_timeframe_trends=major,
            )
            continue

        strategy_prefix, strategy_name = definition
        strategy_id = f"{strategy_prefix}_{timeframe}"
        shape = context.get("candle", {})
        lower, upper = float(shape.get("lower_wick", 0.0)), float(shape.get("upper_wick", 0.0))
        buffer = max(0.12 * atr, 0.02)
        if family == "inside_bar_breakout":
            mother_low = float(pattern["mother_low"])
            mother_high = float(pattern["mother_high"])
            if direction == "bullish":
                stop = mother_low - buffer
                risk = close - stop
            else:
                stop = mother_high + buffer
                risk = stop - close
        elif direction == "bullish":
            structural_levels = [close - lower]
            if context.get("location") == "support" and support:
                structural_levels.append(float(support["price"]))
            if trendline_rejection:
                structural_levels.append(float(trendline["price"]))
            if fibonacci_retracement and fibonacci.get("nearest"):
                structural_levels.append(float(fibonacci["nearest"]["price"]))
            structural = min(structural_levels)
            stop = structural - buffer
            risk = close - stop
        else:
            structural_levels = [close + upper]
            if context.get("location") == "resistance" and resistance:
                structural_levels.append(float(resistance["price"]))
            if trendline_rejection:
                structural_levels.append(float(trendline["price"]))
            if fibonacci_retracement and fibonacci.get("nearest"):
                structural_levels.append(float(fibonacci["nearest"]["price"]))
            structural = max(structural_levels)
            stop = structural + buffer
            risk = stop - close
        if not (math.isfinite(risk) and 0 < risk <= 3.5 * atr):
            record(
                pattern, "REJECTED", "INVALID_STRUCTURAL_RISK",
                "The candle/level invalidation stop is non-positive, non-finite, or wider than 3.5 ATR.",
            )
            continue

        score = 0.48 + min(0.12, 0.12 * float(pattern.get("strength") or 0.0))
        score += 0.16 if at_level else 0.10
        score += 0.12 if aligned else 0.03
        score += 0.06 if context.get("regime") == "trending" else 0.02
        score += 0.04 if context.get("phase") == "retracement" else 0.0
        score += 0.04 if trendline_rejection else 0.0
        score += 0.04 if fibonacci_retracement else 0.0
        confluence = round(min(0.92, score), 4)
        if confluence < 0.66:
            record(
                pattern, "REJECTED", "INSUFFICIENT_CONFLUENCE",
                f"Rule confluence score {confluence:.2f} is below the required 0.66.",
                confluence_score=confluence,
            )
            continue

        target = close + 2.5 * risk if direction == "bullish" else close - 2.5 * risk
        level = support if direction == "bullish" else resistance
        level_price = float(level["price"]) if level else (
            float(pattern["level"]) if pattern.get("level") is not None else None
        )
        identity = "|".join((
            name, timeframe, source_at.isoformat(),
            f"level:{level_price:.2f}" if level_price is not None else "continuation",
        ))
        event_key = f"{strategy_id}|{direction}|{identity}"
        candidate = {
            "strategy_id": strategy_id, "strategy": strategy_name, "state": "TRIGGERED",
            "direction": "buy" if direction == "bullish" else "sell",
            "timeframe": timeframe, "source_bar_at": source_at.isoformat(),
            "event_identity": identity, "event_key": event_key,
            "reference_entry": round(close, 5), "reference_stop": round(stop, 5),
            "reference_target": round(target, 5), "reference_risk_reward": 2.5,
            "trigger_level": round(level_price, 5) if level_price is not None else None,
            "rationale": (
                f"{name} on a completed {timeframe} candle. Market regime={context.get('regime')}; "
                f"structure={context.get('structure')}; location={context.get('location')}. "
                f"{alignment_reason} {pattern.get('description')} Structural invalidation is beyond "
                f"the candle wick/key level with a volatility buffer. Confluence={confluence:.2f}; "
                "this is not a calibrated probability."
            ),
            "invalidation": f"Close beyond structural stop {stop:.2f}; invalidates the candle/level thesis.",
            "data_source": "MT5 broker XAUUSD completed OHLC", "is_order": False,
            "confluence_score": confluence, "pattern": name,
            "location": context.get("location"), "higher_timeframe_alignment": alignment_reason,
            "ranking_score": confluence * 100.0,
        }
        accepted.append(candidate)
        record(
            pattern, "TRIGGERED", "ENTRY_RULES_CONFIRMED",
            "The recognised candle, key-level/range condition, timeframe context and structural risk all passed.",
            strategy_id=strategy_id, event_key=event_key,
            confluence_score=confluence,
        )

    accepted.sort(key=lambda item: float(item["confluence_score"]), reverse=True)
    # Preserve every qualifying pattern. Ranking determines display order, not
    # an arbitrary per-timeframe limit that can hide valid simultaneous setups.
    return accepted


def _build_level_watches(
    contexts: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Expose nearby H1/M15/M5 levels before a candle entry has triggered."""
    watches: list[dict[str, Any]] = []
    for timeframe in ENTRY_TIMEFRAMES:
        context = contexts.get(timeframe, {})
        if context.get("status") != "ready":
            continue
        for side, label, level_data in (
            ("buy", "support", context.get("support")),
            ("sell", "resistance", context.get("resistance")),
        ):
            if not isinstance(level_data, dict):
                continue
            distance = float(level_data.get("distance_atr", math.inf))
            if not math.isfinite(distance) or distance > 0.75:
                continue
            level_price = float(level_data["price"])
            watches.append({
                "timeframe": timeframe,
                "state": "ARMED",
                "direction": side,
                "level_type": label,
                "level": round(level_price, 5),
                "distance_atr": round(distance, 4),
                "touches": int(level_data.get("touches", 0)),
                "last_close": context.get("last_close"),
                "reason_code": "AWAITING_CANDLE_CONFIRMATION",
                "reason": (
                    f"Price is within 0.75 ATR of {label} at {level_price:.2f}; "
                    "waiting for a completed directional rejection, engulfing, or valid false-breakout candle."
                ),
                "data_source": "MT5 broker completed XAUUSD OHLC",
                "is_order": False,
            })
    watches.sort(key=lambda item: (float(item["distance_atr"]), item["timeframe"]))
    return watches[:12]
def analyze_candle_market(candles: dict[str, list[Any]], previous_state: dict[str, Any] | None = None,
                          *, now: datetime | None = None) -> dict[str, Any]:
    """Read XAUUSD market structure top-down and emit fresh candle-based candidates."""
    current = _utc(now) or datetime.now(timezone.utc)
    previous = previous_state if isinstance(previous_state, dict) else {}
    normalized = {tf: _completed_bars(candles.get(tf), tf, current) for tf in ("M5", "M15", "H1", "H4", "D1")}
    contexts = {tf: _market_context(bars, tf) for tf, bars in normalized.items()}
    major = [contexts[tf]["trend"] for tf in ("D1", "H4")
             if contexts[tf].get("status") == "ready" and contexts[tf]["trend"] != "neutral"]
    overall = ("bullish" if major and all(x == "bullish" for x in major) else
               "bearish" if major and all(x == "bearish" for x in major) else
               "conflicting" if major else "undetermined")

    seen = [str(item) for item in previous.get("seen_event_keys", []) if item][-5000:]
    seen_set = set(seen)
    retained: list[dict[str, Any]] = []
    prior_candidates = previous.get("candidates", [])
    for item in prior_candidates if isinstance(prior_candidates, list) else []:
        if not isinstance(item, dict):
            continue
        tf, stamp = str(item.get("timeframe") or ""), _utc(item.get("source_bar_at"))
        if tf in SECONDS and stamp is not None:
            age = (current - stamp).total_seconds()
            if -10 <= age <= SIGNAL_MAX_AGE_SECONDS.get(tf, 2 * SECONDS[tf]):
                retained.append(dict(item))
    retained_keys = {str(item.get("event_key")) for item in retained}
    fresh: list[dict[str, Any]] = []
    pattern_evaluations: list[dict[str, Any]] = []
    for timeframe in ENTRY_TIMEFRAMES:
        for candidate in _candidate_for(
            contexts[timeframe], timeframe, contexts, diagnostics=pattern_evaluations
        ):
            key = str(candidate["event_key"])
            if key in seen_set or key in retained_keys:
                continue
            fresh.append(candidate)
            seen.append(key)
            seen_set.add(key)
            retained_keys.add(key)
    candidates_out = (retained + fresh)[-MAX_CANDIDATES:]

    # Retain an auditable trail of every recognised candle decision. Key by
    # timeframe + completed source candle + pattern + decision so one-second
    # scans cannot flood the journal with duplicate observations.
    pattern_history = [
        dict(item) for item in previous.get("pattern_evaluation_history", [])
        if isinstance(item, dict)
    ][-1500:]
    pattern_history_keys = {
        str(item.get("event_key")) for item in pattern_history if item.get("event_key")
    }
    new_pattern_events: list[dict[str, Any]] = []
    for evaluation in pattern_evaluations:
        identity = "|".join((
            str(evaluation.get("timeframe") or ""),
            str(evaluation.get("source_bar_at") or ""),
            str(evaluation.get("pattern") or ""),
            str(evaluation.get("state") or ""),
            str(evaluation.get("reason_code") or ""),
        ))
        if not identity.strip("|") or identity in pattern_history_keys:
            continue
        event = {
            **evaluation,
            "event_key": identity,
            "evaluated_at": current.isoformat(),
        }
        pattern_history.append(event)
        new_pattern_events.append(event)
        pattern_history_keys.add(identity)
    pattern_history = pattern_history[-1500:]
    pattern_history_counts = {
        state: sum(1 for item in pattern_history if item.get("state") == state)
        for state in ("ARMED", "TRIGGERED", "REJECTED")
    }
    pattern_history_rejection_counts: dict[str, int] = {}
    for item in pattern_history:
        if item.get("state") != "REJECTED":
            continue
        reason_code = str(item.get("reason_code") or "UNKNOWN")
        pattern_history_rejection_counts[reason_code] = (
            pattern_history_rejection_counts.get(reason_code, 0) + 1
        )

    bias_context = contexts.get("H4", {})
    if bias_context.get("status") != "ready":
        bias_context = contexts.get("H1", {})
    base_case = (
        "Continuation toward higher prices is the primary technical scenario." if overall == "bullish" else
        "Continuation toward lower prices is the primary technical scenario." if overall == "bearish" else
        "Major timeframes conflict; directional expansion is not confirmed." if overall == "conflicting" else
        "Fresh higher-timeframe structure is insufficient to establish directional bias."
    )
    support, resistance = bias_context.get("support"), bias_context.get("resistance")
    report = {
        "version": "1.0.0", "symbol": "XAUUSD", "generated_at": current.isoformat(),
        "source": "MT5 broker completed OHLC only",
        "methodology": "trend + key level + completed candle signal",
        "timeframes": contexts, "overall_bias": overall,
        "forecast_horizon": "next 1–3 completed bars; scenario-based, not a point-price prediction",
        "directional_outlook": {
            "base_case": base_case,
            "supporting_context": {tf: contexts[tf].get("trend") for tf in ("D1", "H4", "H1")},
            "invalidation": (
                f"Reassess if H4 structure breaks. Nearest support={support.get('price') if support else 'unavailable'}; "
                f"nearest resistance={resistance.get('price') if resistance else 'unavailable'}."
            ),
            "probability": None,
            "confidence_type": "No statistical probability is claimed; confluence scores are technical rule scores only.",
        },
        "candidate_count": len(candidates_out), "new_candidate_count": len(fresh),
        "candidates": candidates_out,
        "transitions": [{**item, "transition": "IDLE->TRIGGERED"} for item in fresh],
        "observed_patterns": {tf: ctx.get("patterns", []) for tf, ctx in contexts.items() if ctx.get("status") == "ready"},
        "pattern_evaluations": pattern_evaluations,
        "pattern_evaluation_history": pattern_history,
        "pattern_evaluation_history_new_events": new_pattern_events,
        "pattern_evaluation_history_counts": pattern_history_counts,
        "pattern_evaluation_history_rejection_counts": pattern_history_rejection_counts,
        "pattern_evaluation_counts": {
            state: sum(1 for item in pattern_evaluations if item.get("state") == state)
            for state in ("ARMED", "TRIGGERED", "REJECTED")
        },
        "pattern_rejection_counts": {
            code: sum(1 for item in pattern_evaluations if item.get("state") == "REJECTED" and item.get("reason_code") == code)
            for code in sorted({
                str(item.get("reason_code")) for item in pattern_evaluations
                if item.get("state") == "REJECTED"
            })
        },
        "level_watches": _build_level_watches(contexts),
        "data_health": {tf: {"status": ctx.get("status"), "completed_bars": ctx.get("bars", 0),
                             "last_completed_at": ctx.get("last_completed_at")} for tf, ctx in contexts.items()},
        "seen_event_keys": seen[-5000:],
        "limitations": [
            "Candlestick formations are contextual evidence, not guarantees.",
            "Confluence scores are not calibrated win probabilities.",
            "Shadow outcomes exclude commission, swap, slippage and outages.",
            "A forming candle is excluded; no signal is confirmed before close.",
            "Higher-timeframe structure is context, not a precise future-price prediction.",
        ],
    }
    return report
