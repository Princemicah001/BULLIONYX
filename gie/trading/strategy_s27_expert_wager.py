"""S27 — Expert Wager Daily Fibonacci Continuation (shadow-only).

Implements the staged method described in Introduction to Forex Trading by
Expert Wager: D1 240-period LWMA bias, daily breakout, custom 0.0/0.75/100/1.75
Fibonacci structure, rejection, confirmed swing, breakout/stop-hunt entry and
a two-leg 75/25 target plan.

This module emits research candidates only. S27 is deliberately catalogued as
shadow_only and is not eligible for autonomous order submission.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any

STRATEGY_ID = "S27"
STRATEGY_NAME = "Expert Wager Daily Fibonacci Continuation"
TREND_PERIOD = 240
SWING_LEFT = 2
SWING_RIGHT = 2
MAX_DAILY_SWING_LOOKBACK = 90
MAX_CYCLE_AGE_DAYS = 30
MAX_REJECTION_CONFIRM_BARS = 2
MAX_STOP_HUNT_BARS = 2
LEGACY_STOP_POINTS = 100.0


def linear_weighted_moving_average(values: list[float], period: int = TREND_PERIOD) -> float | None:
    """Return the latest completed-bar LWMA; newest close has the highest weight."""
    if period < 1 or len(values) < period:
        return None
    sample = values[-period:]
    denominator = period * (period + 1) / 2
    return sum((index + 1) * value for index, value in enumerate(sample)) / denominator


def _stamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)


def _iso(value: Any) -> str | None:
    stamp = _stamp(value)
    return stamp.isoformat() if stamp else None


def _pivot(bars: list[dict[str, Any]], kind: str, *, after: datetime | None = None) -> dict[str, Any] | None:
    """Find the most recent confirmed 2-left/2-right swing pivot."""
    if len(bars) < SWING_LEFT + SWING_RIGHT + 1:
        return None
    first = max(SWING_LEFT, len(bars) - MAX_DAILY_SWING_LOOKBACK)
    last = len(bars) - SWING_RIGHT
    for index in range(last - 1, first - 1, -1):
        bar = bars[index]
        if after is not None and bar["time"] <= after:
            continue
        left = bars[index - SWING_LEFT:index]
        right = bars[index + 1:index + 1 + SWING_RIGHT]
        if kind == "low":
            valid = all(bar["low"] < item["low"] for item in left + right)
            price = bar["low"]
        else:
            valid = all(bar["high"] > item["high"] for item in left + right)
            price = bar["high"]
        if valid:
            return {"index": index, "time": bar["time"], "price": float(price)}
    return None


def _side_ok(direction: str, price: float, level: float) -> bool:
    return price > level if direction == "buy" else price < level


def _is_touch(bar: dict[str, Any], direction: str, level: float) -> bool:
    return bar["low"] <= level if direction == "buy" else bar["high"] >= level


def _visible_rejection(bar: dict[str, Any], direction: str, level: float) -> bool:
    span = max(float(bar["high"] - bar["low"]), 1e-9)
    body = abs(float(bar["close"] - bar["open"]))
    if direction == "buy":
        wick = min(bar["open"], bar["close"]) - bar["low"]
        return (
            bar["low"] <= level <= bar["close"]
            and bar["close"] > bar["open"]
            and wick >= max(body * 0.7, span * 0.2)
        )
    wick = bar["high"] - max(bar["open"], bar["close"])
    return (
        bar["high"] >= level >= bar["close"]
        and bar["close"] < bar["open"]
        and wick >= max(body * 0.7, span * 0.2)
    )


def _candidate(
    *,
    state: str,
    source_bar: dict[str, Any],
    cycle: dict[str, Any],
    direction: str,
    rationale: str,
    entry: float | None = None,
    stop: float | None = None,
    target: float | None = None,
    entry_mode: str | None = None,
    point_size: float = 0.01,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "strategy_id": STRATEGY_ID,
        "strategy": STRATEGY_NAME,
        "direction": direction,
        "timeframe": "M15",
        "state": state,
        "source_bar_at": source_bar["time"].isoformat(),
        "reference_entry": round(entry, 5) if entry is not None else None,
        "reference_stop": round(stop, 5) if stop is not None else None,
        "reference_target": round(target, 5) if target is not None else None,
        "reference_risk_reward": None,
        "trigger_level": round(float(cycle["fib_075"]), 5),
        "rationale": rationale[:800],
        "invalidation": (
            "The daily cycle is invalidated by a completed D1 close through its "
            "origin swing in the adverse direction, or by a new opposing daily breakout."
        ),
        "data_source": "MT5 broker XAUUSD completed D1/M15 OHLC",
        "is_order": False,
        "execution_eligible": False,
        "shadow_only": True,
        "shadow_max_hold_seconds": 7 * 86400,
        "event_identity": f'{cycle["cycle_id"]}|{cycle.get("phase", "WAITING")}',
        "fibonacci": {
            "0.0": round(float(cycle["fib_0"]), 5),
            "0.75": round(float(cycle["fib_075"]), 5),
            "100.0": round(float(cycle["fib_100"]), 5),
            "1.75": round(float(cycle["fib_175"]), 5),
            "cycle_id": cycle["cycle_id"],
        },
        "lifecycle": cycle,
    }
    if entry is not None and stop is not None and target is not None:
        risk = abs(entry - stop)
        reward = abs(target - entry)
        if risk > 0:
            result["reference_risk_reward"] = round(reward / risk, 5)
        result["entry_mode"] = entry_mode or "confirmed_rejection_swing_break"
        result["target_plan"] = {
            "method": "guide_75_25_two_leg",
            "first_leg_volume_weight": 1.0,
            "first_leg_target_fraction": 0.75,
            "second_leg_volume_weight": 2.0,
            "second_leg_target": round(target, 5),
            "second_leg_stop_distance_points": LEGACY_STOP_POINTS,
            "point_size": point_size,
        }
        first_target = entry + (target - entry) * 0.75
        second_stop = (
            entry - LEGACY_STOP_POINTS * point_size
            if direction == "buy"
            else entry + LEGACY_STOP_POINTS * point_size
        )
        result["shadow_target_legs"] = [
            {
                "name": "first_75_percent_profit_leg",
                "volume_weight": 1.0,
                "stop_loss": round(stop, 5),
                "take_profit": round(first_target, 5),
            },
            {
                "name": "second_25_percent_runner_leg",
                "volume_weight": 2.0,
                "stop_loss": round(second_stop, 5),
                "take_profit": round(target, 5),
            },
        ]
        result["rr_meets_1_5_reference"] = bool(result["reference_risk_reward"] >= 1.5)
    return result


def _new_daily_cycle(d1: list[dict[str, Any]]) -> dict[str, Any] | None:
    # The guide requires a shift-1 D1 LWMA240 and a three-candle sequence:
    # breakout, counter-direction stop-hunt, then continuation. The first
    # breakout candle must also close beyond the previous day's high/low.
    if len(d1) < TREND_PERIOD + 4:
        return None
    values = [float(item["close"]) for item in d1]

    breakout_index = len(d1) - 3
    breakout = d1[breakout_index]
    stop_hunt = d1[breakout_index + 1]
    continuation = d1[breakout_index + 2]
    previous = d1[breakout_index - 1]

    def shifted_lwma(index: int) -> float | None:
        if index < TREND_PERIOD:
            return None
        return linear_weighted_moving_average(
            values[index - TREND_PERIOD:index], TREND_PERIOD
        )

    prior_lwma = shifted_lwma(breakout_index - 1)
    breakout_lwma = shifted_lwma(breakout_index)
    stop_hunt_lwma = shifted_lwma(breakout_index + 1)
    continuation_lwma = shifted_lwma(breakout_index + 2)
    if None in (prior_lwma, breakout_lwma, stop_hunt_lwma, continuation_lwma):
        return None

    bullish_sequence = (
        previous["close"] <= prior_lwma
        and breakout["close"] > breakout_lwma
        and breakout["close"] > previous["high"]
        and stop_hunt["close"] < stop_hunt["open"]
        and stop_hunt["close"] > stop_hunt_lwma
        and continuation["close"] > continuation["open"]
        and continuation["close"] > stop_hunt["close"]
        and continuation["close"] > continuation_lwma
    )
    bearish_sequence = (
        previous["close"] >= prior_lwma
        and breakout["close"] < breakout_lwma
        and breakout["close"] < previous["low"]
        and stop_hunt["close"] > stop_hunt["open"]
        and stop_hunt["close"] < stop_hunt_lwma
        and continuation["close"] < continuation["open"]
        and continuation["close"] < stop_hunt["close"]
        and continuation["close"] < continuation_lwma
    )

    if bullish_sequence:
        direction = "buy"
        origin = _pivot(d1[:breakout_index], "low")
        if origin is None or origin["price"] >= breakout["high"]:
            return None
        fib_0 = float(breakout["high"])
        fib_100 = float(origin["price"])
        span = fib_0 - fib_100
        if span <= 0:
            return None
        fib_075 = fib_0 - 0.75 * span
        fib_175 = fib_0 + 0.75 * span
    elif bearish_sequence:
        direction = "sell"
        origin = _pivot(d1[:breakout_index], "high")
        if origin is None or origin["price"] <= breakout["low"]:
            return None
        fib_0 = float(breakout["low"])
        fib_100 = float(origin["price"])
        span = fib_100 - fib_0
        if span <= 0:
            return None
        fib_075 = fib_0 + 0.75 * span
        fib_175 = fib_0 - 0.75 * span
    else:
        return None

    breakout_at = breakout["time"]
    confirmed_at = continuation["time"] + timedelta(days=1)
    cycle_id = f'{direction}|{breakout_at.isoformat()}|{origin["time"].isoformat()}'
    return {
        "cycle_id": cycle_id,
        "direction": direction,
        "phase": "WAIT_REJECTION",
        "breakout_at": breakout_at.isoformat(),
        "ready_after": confirmed_at.isoformat(),
        "trend_confirmation": {
            "breakout_at": breakout["time"].isoformat(),
            "stop_hunt_at": stop_hunt["time"].isoformat(),
            "continuation_at": continuation["time"].isoformat(),
            "lwma_period": TREND_PERIOD,
            "lwma_shift": 1,
            "directional_sequence_confirmed": True,
        },
        "origin_swing_at": origin["time"].isoformat(),
        "origin_swing_price": round(float(origin["price"]), 5),
        "breakout_high": round(float(breakout["high"]), 5),
        "breakout_low": round(float(breakout["low"]), 5),
        "d1_lwma240": round(float(breakout_lwma), 5),
        "fib_0": round(fib_0, 5),
        "fib_075": round(fib_075, 5),
        "fib_100": round(fib_100, 5),
        "fib_175": round(fib_175, 5),
        "pending_touch": None,
        "rejection_at": None,
        "post_rejection_bars": [],
        "swing_trigger": None,
        "break_at": None,
        "last_processed_m15_at": None,
        "limit_armed_at": None,
        "used": False,
        "created_at": breakout_at.isoformat(),
    }


def evaluate_s27(
    daily_bars: list[dict[str, Any]],
    m15_bars: list[dict[str, Any]],
    previous: dict[str, Any] | None,
    *,
    now: datetime,
    point_size: float = 0.01,
) -> dict[str, Any] | None:
    """Advance the S27 lifecycle and return one shadow candidate/evaluation."""
    previous = previous if isinstance(previous, dict) else {}
    cycle = dict(previous.get("lifecycle") or {})

    # Runtime state is JSON-persisted by TradeJournal. Restore candle times
    # from ISO strings before advancing the post-rejection swing sequence.
    restored_post: list[dict[str, Any]] = []
    for raw_bar in cycle.get("post_rejection_bars", []):
        if not isinstance(raw_bar, dict):
            continue
        stamp = _stamp(raw_bar.get("time"))
        if stamp is None:
            continue
        try:
            restored = {
                "time": stamp,
                "open": float(raw_bar["open"]),
                "high": float(raw_bar["high"]),
                "low": float(raw_bar["low"]),
                "close": float(raw_bar["close"]),
                "volume": float(raw_bar.get("volume", 0.0) or 0.0),
            }
        except (KeyError, TypeError, ValueError):
            continue
        if all(math.isfinite(restored[key]) for key in ("open", "high", "low", "close", "volume")):
            restored_post.append(restored)
    cycle["post_rejection_bars"] = restored_post

    point = float(point_size)
    if not math.isfinite(point) or point <= 0:
        point = 0.01

    breakout_candidate = _new_daily_cycle(daily_bars)
    if breakout_candidate is not None:
        old_id = str(cycle.get("cycle_id") or "")
        new_id = str(breakout_candidate.get("cycle_id") or "")
        old_direction = str(cycle.get("direction") or "")
        opposing = bool(old_direction and old_direction != breakout_candidate["direction"])
        old_complete = bool(cycle.get("used") or cycle.get("phase") in {"COMPLETE", "INVALIDATED"})
        if not cycle or old_complete or opposing or old_id == new_id:
            if old_id != new_id:
                cycle = breakout_candidate

    if not cycle:
        return None

    direction = str(cycle.get("direction", ""))
    if direction not in {"buy", "sell"}:
        return None

    breakout_at = _stamp(cycle.get("breakout_at"))
    fallback_stamp = (
        _stamp(previous.get("source_bar_at"))
        or _stamp(cycle.get("last_processed_m15_at"))
        or _stamp(cycle.get("ready_after"))
        or breakout_at
        or now
    )
    source_bar = (
        m15_bars[-1] if m15_bars
        else daily_bars[-1] if daily_bars
        else {"time": fallback_stamp}
    )
    if breakout_at is None or (now - breakout_at).total_seconds() > MAX_CYCLE_AGE_DAYS * 86400:
        cycle["phase"] = "INVALIDATED"
        cycle["used"] = True

    # Invalidate the cycle when a later completed D1 close breaks the origin
    # swing on the wrong side. Do not treat a wick alone as invalidation.
    if not cycle.get("used") and cycle.get("phase") not in {"COMPLETE", "INVALIDATED"}:
        for bar in daily_bars:
            stamp = _stamp(bar["time"])
            if stamp is None or stamp <= breakout_at:
                continue
            adverse_close = (
                bar["close"] < float(cycle["fib_100"])
                if direction == "buy"
                else bar["close"] > float(cycle["fib_100"])
            )
            if adverse_close:
                cycle["phase"] = "INVALIDATED"
                cycle["used"] = True
                cycle["invalidated_at"] = bar["time"].isoformat()
                break

    # A completed D1 close beyond the breakout extreme arms the guide's
    # alternative limit-at-0.75 route. The limit is only considered on a later
    # daily bar, never on the bar that created the Fibonacci cycle.
    if not cycle.get("used") and cycle.get("phase") not in {"WAIT_LIMIT_FILL", "COMPLETE", "INVALIDATED"}:
        for bar in daily_bars:
            if _stamp(bar["time"]) <= breakout_at:
                continue
            crossed = (
                bar["close"] > float(cycle["fib_0"])
                if direction == "buy"
                else bar["close"] < float(cycle["fib_0"])
            )
            if crossed:
                cycle["phase"] = "WAIT_LIMIT_FILL"
                cycle["limit_armed_at"] = (bar["time"] + timedelta(days=1)).isoformat()
                cycle["pending_touch"] = None
                break

    if cycle.get("phase") == "WAIT_LIMIT_FILL" and not cycle.get("used"):
        armed_at = _stamp(cycle.get("limit_armed_at"))
        previous_m15 = None
        for bar in m15_bars:
            if armed_at is not None and bar["time"] <= armed_at:
                continue
            if previous_m15 is not None:
                touched = (
                    previous_m15["close"] > float(cycle["fib_075"]) >= bar["low"]
                    if direction == "buy"
                    else previous_m15["close"] < float(cycle["fib_075"]) <= bar["high"]
                )
                if touched:
                    entry = float(cycle["fib_075"])
                    stop = (
                        entry - LEGACY_STOP_POINTS * point
                        if direction == "buy"
                        else entry + LEGACY_STOP_POINTS * point
                    )
                    target = float(cycle["fib_175"])
                    cycle["phase"] = "COMPLETE"
                    cycle["used"] = True
                    cycle["last_processed_m15_at"] = bar["time"].isoformat()
                    return _candidate(
                        state="TRIGGERED",
                        source_bar=bar,
                        cycle=cycle,
                        direction=direction,
                        entry=entry,
                        stop=stop,
                        target=target,
                        entry_mode="daily_close_100_limit_at_075",
                        rationale=(
                            "A later completed D1 close crossed the cycle's 0.0 breakout extreme. "
                            "The guide's 0.75 limit-entry condition was filled on this M15 bar; "
                            "the 1.75 extension is the final target and the stop is 100 broker points."
                        ),
                        point_size=point,
                    )
            previous_m15 = bar
        cycle["last_processed_m15_at"] = (
            m15_bars[-1]["time"].isoformat() if m15_bars else cycle.get("last_processed_m15_at")
        )
        return _candidate(
            state="ARMED",
            source_bar=source_bar,
            cycle=cycle,
            direction=direction,
            rationale="Daily extension confirmed; waiting for price to retrace to the 0.75 limit level.",
            point_size=point,
        )

    if cycle.get("phase") == "INVALIDATED":
        return _candidate(
            state="INVALIDATED",
            source_bar=source_bar,
            cycle=cycle,
            direction=direction,
            rationale="The daily cycle was invalidated by a completed close beyond its originating swing or by expiry.",
            point_size=point,
        )

    if cycle.get("used") or cycle.get("phase") == "COMPLETE":
        cycle["phase"] = "COMPLETE"
        return _candidate(
            state="ARMED",
            source_bar=source_bar,
            cycle=cycle,
            direction=direction,
            rationale="This Fibonacci cycle has been consumed or invalidated; no further entries are allowed until a fresh daily breakout.",
            point_size=point,
        )

    # Process each newly completed M15 candle once. State is retained in the
    # journal-backed strategy radar between polls and process restarts.
    last_processed = _stamp(cycle.get("last_processed_m15_at"))
    ready_after = _stamp(cycle.get("ready_after"))
    new_bars = [
        bar for bar in m15_bars
        if (last_processed is None or bar["time"] > last_processed)
        and (ready_after is None or bar["time"] > ready_after)
    ]
    for bar in new_bars:
        level = float(cycle["fib_075"])
        phase = str(cycle.get("phase", "WAIT_REJECTION"))

        if phase == "WAIT_REJECTION":
            if _is_touch(bar, direction, level):
                if _visible_rejection(bar, direction, level):
                    cycle["phase"] = "WAIT_SWING"
                    cycle["rejection_at"] = bar["time"].isoformat()
                    cycle["post_rejection_bars"] = [bar]
                    cycle["pending_touch"] = None
                else:
                    cycle["pending_touch"] = {
                        "time": bar["time"].isoformat(),
                        "close": float(bar["close"]),
                    }
            elif cycle.get("pending_touch"):
                pending = cycle["pending_touch"]
                touch_at = _stamp(pending.get("time"))
                age = (
                    (bar["time"] - touch_at).total_seconds() / 900.0
                    if touch_at else MAX_REJECTION_CONFIRM_BARS + 1
                )
                confirmed = (
                    bar["close"] > bar["open"] and bar["close"] > level
                    if direction == "buy"
                    else bar["close"] < bar["open"] and bar["close"] < level
                )
                if confirmed and 0 < age <= MAX_REJECTION_CONFIRM_BARS:
                    cycle["phase"] = "WAIT_SWING"
                    cycle["rejection_at"] = bar["time"].isoformat()
                    cycle["post_rejection_bars"] = [bar]
                    cycle["pending_touch"] = None
                elif age > MAX_REJECTION_CONFIRM_BARS:
                    cycle["pending_touch"] = None

        elif phase == "WAIT_SWING":
            post = list(cycle.get("post_rejection_bars") or [])
            if not post or bar["time"] > post[-1]["time"]:
                post.append(bar)
            post = post[-120:]
            cycle["post_rejection_bars"] = post
            if len(post) >= 5:
                pivot_bar = post[-3]
                left = post[-5:-3]
                right = post[-2:]
                if direction == "buy":
                    confirmed = all(
                        pivot_bar["high"] > item["high"] for item in left + right
                    )
                    trigger = float(pivot_bar["high"])
                else:
                    confirmed = all(
                        pivot_bar["low"] < item["low"] for item in left + right
                    )
                    trigger = float(pivot_bar["low"])
                if confirmed:
                    cycle["swing_trigger"] = round(trigger, 5)
                    cycle["swing_at"] = pivot_bar["time"].isoformat()
                    cycle["phase"] = "WAIT_BREAK"

        elif phase == "WAIT_BREAK":
            swing_at = _stamp(cycle.get("swing_at"))
            level_to_break = float(cycle.get("swing_trigger") or 0.0)
            if swing_at and bar["time"] > swing_at:
                crossed = (
                    bar["close"] > level_to_break
                    if direction == "buy"
                    else bar["close"] < level_to_break
                )
                if crossed:
                    cycle["phase"] = "WAIT_STOP_HUNT"
                    cycle["break_at"] = bar["time"].isoformat()
                    cycle["stop_hunt_bars_remaining"] = MAX_STOP_HUNT_BARS

        elif phase == "WAIT_STOP_HUNT":
            break_at = _stamp(cycle.get("break_at"))
            if break_at and bar["time"] > break_at:
                bars_remaining = int(cycle.get("stop_hunt_bars_remaining", MAX_STOP_HUNT_BARS))
                level_to_retest = float(cycle.get("swing_trigger") or 0.0)
                held = (
                    bar["low"] <= level_to_retest + point * 5
                    and bar["close"] > level_to_retest
                    and bar["close"] > bar["open"]
                    if direction == "buy"
                    else bar["high"] >= level_to_retest - point * 5
                    and bar["close"] < level_to_retest
                    and bar["close"] < bar["open"]
                )
                if held:
                    post = list(cycle.get("post_rejection_bars") or [])
                    post.append(bar)
                    stop_pivot = _pivot(
                        m15_bars,
                        "low" if direction == "buy" else "high",
                    )
                    structural_stop = (
                        float(stop_pivot["price"])
                        if stop_pivot is not None
                        else (
                            min(float(item["low"]) for item in post)
                            if direction == "buy"
                            else max(float(item["high"]) for item in post)
                        )
                    )
                    entry = float(bar["close"])
                    target = float(cycle["fib_0"])
                    correct_geometry = (
                        structural_stop < entry < target
                        if direction == "buy"
                        else target < entry < structural_stop
                    )
                    if correct_geometry:
                        cycle["phase"] = "COMPLETE"
                        cycle["used"] = True
                        cycle["last_processed_m15_at"] = bar["time"].isoformat()
                        return _candidate(
                            state="TRIGGERED",
                            source_bar=bar,
                            cycle=cycle,
                            direction=direction,
                            entry=entry,
                            stop=structural_stop,
                            target=target,
                            entry_mode="fib_075_rejection_confirmed_swing_break",
                            rationale=(
                                "D1 LWMA240 bias and previous-day breakout established the cycle; "
                                "price rejected 0.75, formed a confirmed 2-left/2-right swing, "
                                "broke that swing, then retested and held it in the guide's "
                                "stop-hunt confirmation candle. Target is the 0.0 breakout extreme."
                            ),
                            point_size=point,
                        )
                    cycle["phase"] = "COMPLETE"
                    cycle["used"] = True
                else:
                    bars_remaining -= 1
                    cycle["stop_hunt_bars_remaining"] = bars_remaining
                    if bars_remaining <= 0:
                        cycle["phase"] = "COMPLETE"
                        cycle["used"] = True

        cycle["last_processed_m15_at"] = bar["time"].isoformat()

    latest = source_bar
    phase_text = str(cycle.get("phase", "WAIT_REJECTION")).replace("_", " ").lower()
    reason = {
        "WAIT_REJECTION": "Daily LWMA240 trend and previous-day breakout are confirmed; waiting for a 0.75 Fibonacci rejection.",
        "WAIT_SWING": "The 0.75 rejection is confirmed; waiting for a 2-left/2-right continuation swing to form.",
        "WAIT_BREAK": "The continuation swing is confirmed; waiting for a completed M15 close through its boundary.",
        "WAIT_STOP_HUNT": "The swing breakout is confirmed; waiting for the post-break retest/stop-hunt candle to hold.",
    }.get(str(cycle.get("phase")), f"S27 is in {phase_text}.")
    return _candidate(
        state="ARMED",
        source_bar=latest,
        cycle=cycle,
        direction=direction,
        rationale=reason,
        point_size=point,
    )
