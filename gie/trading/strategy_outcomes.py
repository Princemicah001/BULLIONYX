"""Persistent, quote-side shadow outcomes for individual Strategy Brain signals.

These are simulated candidate outcomes, not broker fills or realised account P/L.
Entries use the first fresh executable-side quote observed after a completed-bar
trigger. Exits use subsequent executable-side quotes. Commission, swap, broker
slippage and outages are not modelled, so shadow statistics are research evidence
only and must never be presented as actual trading performance.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from .strategy_brain import CATALOG, SECONDS, SIGNAL_MAX_AGE_SECONDS
from .candle_intelligence import CANDLE_STRATEGY_CATALOG

ACTIVE_IDS = {
    str(item["id"]).upper()
    for item in CATALOG
    if str(item.get("status", "")).lower() == "active"
}
ACTIVE_IDS.update(CANDLE_STRATEGY_CATALOG.keys())
MAX_OPEN_SHADOW = 500
MAX_CLOSED_SHADOW = 5000
MAX_SEEN_EVENTS = 10000


def _utc(value: datetime | str | None, fallback: datetime) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return fallback
    if value is None:
        return fallback
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _required_utc(value: datetime | str | None) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _finite(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _summary(open_items: list[dict[str, Any]], closed: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "open_candidates": len(open_items),
        "closed_candidates": len(closed),
        "orders_submitted": False,
        "model": "quote_side_shadow_simulation",
        "cost_limitations": "Spread is reflected by bid/ask entry and exit sides; commission, swap, broker slippage and outage latency are not modelled.",
    }


def advance_strategy_outcomes(
    state: dict[str, Any] | None,
    candidates: Iterable[dict[str, Any]],
    *,
    bid: float,
    ask: float,
    now: datetime | None = None,
    quote_fresh: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Advance open shadow candidates and register new triggered signals."""
    current = now or datetime.now(timezone.utc)
    current = _utc(current, datetime.now(timezone.utc))
    old = state if isinstance(state, dict) else {}
    open_items = [
        dict(item) for item in old.get("open", [])
        if isinstance(item, dict)
    ][-MAX_OPEN_SHADOW:]
    closed = [
        dict(item) for item in old.get("closed", [])
        if isinstance(item, dict)
    ][-MAX_CLOSED_SHADOW:]
    seen = [
        str(item) for item in old.get("seen_event_keys", [])
        if item
    ][-MAX_SEEN_EVENTS:]
    seen_set = set(seen)
    registered = 0
    newly_closed: list[dict[str, Any]] = []
    expired_signals = 0

    bid_value = _finite(bid)
    ask_value = _finite(ask)
    quote_ok = bool(
        quote_fresh
        and bid_value is not None
        and ask_value is not None
        and bid_value > 0
        and ask_value >= bid_value
    )

    if quote_ok:
        survivors: list[dict[str, Any]] = []
        for item in open_items:
            direction = str(item.get("direction", "")).lower()
            exit_quote = bid_value if direction == "buy" else ask_value
            entry = _finite(item.get("entry_price"))
            stop = _finite(item.get("stop_loss"))
            target = _finite(item.get("take_profit"))
            risk = _finite(item.get("risk_distance"))
            if direction not in {"buy", "sell"} or None in (entry, stop, target, risk) or risk <= 0:
                continue

            signed_move = (exit_quote - entry) if direction == "buy" else (entry - exit_quote)
            current_r = signed_move / risk
            item["max_favourable_r"] = round(max(
                float(item.get("max_favourable_r", 0.0)),
                current_r,
                0.0,
            ), 5)
            item["max_adverse_r"] = round(max(
                float(item.get("max_adverse_r", 0.0)),
                -current_r,
                0.0,
            ), 5)
            item["last_quote_price"] = round(exit_quote, 5)
            item["last_observed_at"] = current.isoformat()

            stop_hit = exit_quote <= stop if direction == "buy" else exit_quote >= stop
            target_hit = exit_quote >= target if direction == "buy" else exit_quote <= target
            expiry = _utc(item.get("expires_at"), current)
            exit_reason = (
                "stop_loss" if stop_hit
                else "take_profit" if target_hit
                else "time_expiry" if current >= expiry
                else None
            )
            if exit_reason is None:
                survivors.append(item)
                continue

            pnl_r = signed_move / risk
            completed = {
                **item,
                "status": "closed",
                "closed_at": current.isoformat(),
                "exit_price": round(exit_quote, 5),
                "exit_reason": exit_reason,
                "pnl_r": round(pnl_r, 5),
                "outcome": "win" if pnl_r > 0 else "loss" if pnl_r < 0 else "breakeven",
            }
            closed.append(completed)
            newly_closed.append(completed)
        open_items = survivors

        active_open_keys = {str(item.get("event_key")) for item in open_items}
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            if str(candidate.get("state", "")).upper() != "TRIGGERED":
                continue
            strategy_id = str(candidate.get("strategy_id", "")).upper()
            if strategy_id not in ACTIVE_IDS:
                continue

            event_key = str(candidate.get("event_key") or "").strip()
            if not event_key or event_key in seen_set or event_key in active_open_keys:
                continue

            timeframe = str(candidate.get("timeframe", "")).upper()
            bar_seconds = SECONDS.get(timeframe)
            if not bar_seconds:
                continue
            source_at = _required_utc(candidate.get("source_bar_at"))
            if source_at is None:
                expired_signals += 1
                seen.append(event_key)
                seen_set.add(event_key)
                continue
            age = (current - source_at).total_seconds()
            max_signal_age = SIGNAL_MAX_AGE_SECONDS.get(
                timeframe, 2 * bar_seconds
            )
            if age < -5 or age > max_signal_age:
                expired_signals += 1
                seen.append(event_key)
                seen_set.add(event_key)
                continue

            direction = str(candidate.get("direction", "")).lower()
            reference_entry = _finite(candidate.get("reference_entry"))
            stop = _finite(candidate.get("reference_stop"))
            target = _finite(candidate.get("reference_target"))
            if direction not in {"buy", "sell"} or None in (reference_entry, stop, target):
                continue

            entry = ask_value if direction == "buy" else bid_value
            reference_risk = abs(reference_entry - stop)
            reference_reward = abs(target - reference_entry)
            if reference_risk <= 0 or reference_reward <= 0:
                expired_signals += 1
                seen.append(event_key)
                seen_set.add(event_key)
                continue
            # Re-anchor the structural stop/target distances to the actual
            # executable-side shadow entry, just as execution re-anchors a fill.
            risk = reference_risk
            if direction == "buy":
                live_stop = entry - reference_risk
                live_target = entry + reference_reward
            else:
                live_stop = entry + reference_risk
                live_target = entry - reference_reward
            if not (live_stop < entry < live_target) if direction == "buy" else not (live_target < entry < live_stop):
                expired_signals += 1
                seen.append(event_key)
                seen_set.add(event_key)
                continue
            expiry_at = source_at + timedelta(
                seconds=SIGNAL_MAX_AGE_SECONDS.get(timeframe, 2 * bar_seconds)
            )
            if current >= expiry_at:
                expired_signals += 1
                seen.append(event_key)
                seen_set.add(event_key)
                continue
            item = {
                "event_key": event_key,
                "strategy_id": strategy_id,
                "strategy": str(candidate.get("strategy", strategy_id)),
                "direction": direction,
                "timeframe": timeframe,
                "source_bar_at": source_at.isoformat(),
                "registered_at": current.isoformat(),
                "entry_price": round(entry, 5),
                "reference_entry": reference_entry,
                "reference_entry_deviation": round(entry - reference_entry, 5),
                "stop_loss": round(live_stop, 5),
                "take_profit": round(live_target, 5),
                "reference_stop": stop,
                "reference_target": target,
                "risk_distance": round(risk, 5),
                "reference_risk_reward": candidate.get("reference_risk_reward"),
                "expires_at": expiry_at.isoformat(),
                "max_favourable_r": 0.0,
                "max_adverse_r": 0.0,
                "last_quote_price": round(entry, 5),
                "last_observed_at": current.isoformat(),
                "status": "open",
                "model": "quote_side_shadow_simulation",
                "rationale": str(candidate.get("rationale", ""))[:500],
            }
            if len(open_items) >= MAX_OPEN_SHADOW:
                break
            open_items.append(item)
            active_open_keys.add(event_key)
            seen.append(event_key)
            seen_set.add(event_key)
            registered += 1

    state_out = {
        "version": "1.0.0",
        "updated_at": current.isoformat(),
        "open": open_items[-MAX_OPEN_SHADOW:],
        "closed": closed[-MAX_CLOSED_SHADOW:],
        "seen_event_keys": seen[-MAX_SEEN_EVENTS:],
        "tracking_paused_for_stale_quote": not quote_ok,
    }
    summary = _summary(state_out["open"], state_out["closed"])
    summary.update({
        "registered_this_update": registered,
        "closed_this_update": len(newly_closed),
        "expired_signals_skipped": expired_signals,
        "newly_closed": newly_closed,
        "tracking_paused_for_stale_quote": not quote_ok,
    })
    return state_out, summary


def summarize_shadow_strategy_outcomes(
    records: Iterable[dict[str, Any]],
    *,
    min_sample_size: int = 30,
) -> list[dict[str, Any]]:
    """Summarise independently simulated strategy candidates in R units."""
    from .candle_intelligence import CANDLE_STRATEGY_CATALOG

    definitions = {str(item["id"]).upper(): item for item in CATALOG}
    definitions.update(CANDLE_STRATEGY_CATALOG)
    stats: dict[str, list[dict[str, Any]]] = {key: [] for key in definitions}
    for record in records:
        if not isinstance(record, dict) or record.get("status") != "closed":
            continue
        strategy_id = str(record.get("strategy_id", "")).upper()
        pnl_r = _finite(record.get("pnl_r"))
        if strategy_id in stats and pnl_r is not None:
            stats[strategy_id].append(record)

    floor = max(1, int(min_sample_size))
    output: list[dict[str, Any]] = []
    for strategy_id, definition in definitions.items():
        rows = stats[strategy_id]
        r_values = [_finite(row.get("pnl_r")) for row in rows]
        r_values = [value for value in r_values if value is not None]
        wins = [value for value in r_values if value > 0]
        losses = [value for value in r_values if value < 0]
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        count = len(r_values)
        expectancy = sum(r_values) / count if count else None
        pf = gross_profit / gross_loss if gross_loss > 0 else None
        sample_sufficient = count >= floor
        positive = (
            sample_sufficient
            and expectancy is not None
            and expectancy > 0
            and pf is not None
            and pf > 1.0
        )
        if not count:
            state = "no_shadow_outcomes"
        elif not sample_sufficient:
            state = "insufficient_sample"
        elif positive:
            state = "positive_observed_not_validated"
        else:
            state = "negative_or_inconclusive"
        output.append({
            "strategy_id": strategy_id,
            "name": definition.get("name", strategy_id),
            "catalogue_status": definition.get("status", "unknown"),
            "timeframe": definition.get("tf", ""),
            "shadow_closed_candidates": count,
            "closed_trades": count,
            "winning_candidates": len(wins),
            "losing_candidates": len(losses),
            "win_rate": round(len(wins) / count, 4) if count else None,
            "net_r": round(sum(r_values), 5),
            "expectancy_r": round(expectancy, 5) if expectancy is not None else None,
            "profit_factor_r": round(pf, 5) if pf is not None else None,
            "profit_factor": round(pf, 5) if pf is not None else None,
            "average_mae_r": round(
                sum(float(row.get("max_adverse_r", 0.0)) for row in rows) / count, 5
            ) if count else None,
            "average_mfe_r": round(
                sum(float(row.get("max_favourable_r", 0.0)) for row in rows) / count, 5
            ) if count else None,
            "minimum_sample_size": floor,
            "sample_sufficient": sample_sufficient,
            "performance_state": state,
            "eligible_for_adaptive_preference": bool(
                str(definition.get("status", "")).lower() == "active" and positive
            ),
            "measurement": "shadow_candidate_R_not_realised_account_PnL",
            "model": "quote_side_shadow_simulation",
        })
    return output
