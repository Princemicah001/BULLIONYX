"""Independent historical replay for the deterministic XAUUSD Strategy Brain.

Each active strategy is tested as an isolated strategy account. Signals are
identified only from completed higher-timeframe candles and filled no earlier
than the next M1 bar. MT5 OHLC is treated as bid data; buys pay ask to enter and
sell positions pay ask to exit. Same-bar stop/target ambiguity resolves to the
stop. The simulator is research-only and never submits broker orders.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any

from .strategy_brain import CATALOG, SECONDS, scan_strategy_brain

_TIMEFRAMES = ("M5", "M15", "H1", "H4", "D1")


def _get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def _stamp(row: Any) -> datetime | None:
    value = _get(row, "timestamp", _get(row, "time"))
    if value is None:
        return None
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _number(row: Any, key: str) -> float | None:
    try:
        value = float(_get(row, key))
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _floor_volume(raw: float, step: float, minimum: float, maximum: float) -> float:
    if raw < minimum or step <= 0:
        return 0.0
    steps = math.floor((raw + 1e-12) / step)
    value = min(steps * step, maximum)
    return round(value, 8)


def _blank_stats(definition: dict[str, Any], initial_equity: float) -> dict[str, Any]:
    return {
        "strategy_id": definition["id"],
        "name": definition["name"],
        "catalogue_status": definition["status"],
        "timeframe": definition["tf"],
        "signals": 0,
        "closed_trades": 0,
        "winning_trades": 0,
        "losing_trades": 0,
        "breakeven_trades": 0,
        "minimum_lot_rejections": 0,
        "daily_risk_rejections": 0,
        "spread_rejections": 0,
        "exposure_rejections": 0,
        "net_pnl_usd": 0.0,
        "gross_profit_usd": 0.0,
        "gross_loss_usd": 0.0,
        "expectancy_r": None,
        "profit_factor": None,
        "win_rate": None,
        "max_drawdown_usd": 0.0,
        "max_drawdown_pct": 0.0,
        "initial_equity": initial_equity,
        "final_equity": initial_equity,
        "trades": [],
        "_equity": initial_equity,
        "_peak": initial_equity,
        "_daily": {},
        "_r": [],
        "_halted": False,
    }


def run_strategy_brain_backtest(
    candles: dict[str, list[Any]],
    *,
    initial_equity: float = 1000.0,
    risk_per_trade_pct: float = 0.25,
    max_daily_loss_pct: float = 1.0,
    max_drawdown_pct: float = 2.0,
    spread_points: float = 20.0,
    point: float = 0.01,
    slippage_points: float = 1.0,
    contract_size: float = 100.0,
    min_lot: float = 0.01,
    max_lot: float = 100.0,
    lot_step: float = 0.01,
    commission_per_lot: float = 7.0,
    max_spread_points: float = 50.0,
    leverage: float = 100.0,
    max_total_exposure_pct: float = 10.0,
    evaluation_start: datetime | str | None = None,
    evaluation_end: datetime | str | None = None,
) -> dict[str, Any]:
    """Replay Strategy Brain signals against M1 OHLC using conservative fills."""
    numeric_inputs = (
        initial_equity, risk_per_trade_pct, max_daily_loss_pct, max_drawdown_pct,
        spread_points, point, slippage_points, contract_size, min_lot,
        max_lot, lot_step, commission_per_lot, max_spread_points,
        leverage, max_total_exposure_pct,
    )
    try:
        finite_inputs = all(math.isfinite(float(value)) for value in numeric_inputs)
    except (TypeError, ValueError):
        finite_inputs = False
    if not finite_inputs:
        raise ValueError("All replay inputs must be finite numbers")
    if initial_equity <= 0:
        raise ValueError("initial_equity must be positive")
    if not 0 < risk_per_trade_pct <= 5:
        raise ValueError("risk_per_trade_pct must be greater than 0 and no more than 5")
    if not 0 < max_daily_loss_pct <= 20:
        raise ValueError("max_daily_loss_pct must be greater than 0 and no more than 20")
    if not 0 < max_drawdown_pct <= 50:
        raise ValueError("max_drawdown_pct must be greater than 0 and no more than 50")
    if point <= 0 or contract_size <= 0 or lot_step <= 0 or min_lot <= 0 or max_lot < min_lot:
        raise ValueError("Invalid broker instrument specification")
    if spread_points < 0 or slippage_points < 0 or commission_per_lot < 0:
        raise ValueError("Spread, slippage and commission cannot be negative")
    if max_spread_points <= 0 or leverage <= 0 or not 0 < max_total_exposure_pct <= 100:
        raise ValueError("Invalid spread, leverage or exposure limit")

    evaluation_start_at = (
        _stamp({"timestamp": evaluation_start}) if evaluation_start is not None else None
    )
    evaluation_end_at = (
        _stamp({"timestamp": evaluation_end}) if evaluation_end is not None else None
    )
    if evaluation_start is not None and evaluation_start_at is None:
        raise ValueError("evaluation_start must be a valid datetime or ISO-8601 timestamp")
    if evaluation_end is not None and evaluation_end_at is None:
        raise ValueError("evaluation_end must be a valid datetime or ISO-8601 timestamp")
    if evaluation_start_at and evaluation_end_at and evaluation_end_at <= evaluation_start_at:
        raise ValueError("evaluation_end must be later than evaluation_start")

    source = {
        tf: sorted(
            [row for row in (candles.get(tf, []) or []) if _stamp(row) is not None],
            key=lambda row: _stamp(row),
        )
        for tf in (*_TIMEFRAMES, "M1")
    }
    m1 = source["M1"]
    if len(m1) < 3:
        raise ValueError("At least three valid M1 candles are required for next-bar execution replay")

    definitions = {str(item["id"]): item for item in CATALOG}
    stats = {
        key: _blank_stats(definition, float(initial_equity))
        for key, definition in definitions.items()
    }
    active_ids = {
        str(item["id"]) for item in CATALOG
        if str(item.get("status", "")).lower() == "active"
    }

    spread = float(spread_points) * float(point)
    slippage = float(slippage_points) * float(point)
    brain_state: dict[str, Any] = {}
    pending: dict[str, dict[str, Any]] = {}
    open_positions: dict[str, dict[str, Any]] = {}
    scan_calls = 0
    rejected_unexecutable = 0
    rejected_risk = 0
    rejected_spread = 0
    rejected_exposure = 0

    def close_trade(strategy_id: str, position: dict[str, Any], exit_price: float,
                    exit_at: datetime, reason: str) -> None:
        row = stats[strategy_id]
        sign = 1.0 if position["direction"] == "buy" else -1.0
        gross = (
            sign
            * (exit_price - position["entry_price"])
            * position["lots"]
            * contract_size
        )
        commission = position["lots"] * commission_per_lot
        net = gross - commission
        risk_usd = position["risk_usd"]
        pnl_r = net / risk_usd if risk_usd > 0 else 0.0
        row["_equity"] = round(row["_equity"] + net, 2)
        row["_peak"] = max(row["_peak"], row["_equity"])
        drawdown = max(0.0, row["_peak"] - row["_equity"])
        drawdown_pct = drawdown / row["_peak"] * 100.0 if row["_peak"] > 0 else 0.0
        row["max_drawdown_usd"] = round(max(row["max_drawdown_usd"], drawdown), 2)
        row["max_drawdown_pct"] = round(max(row["max_drawdown_pct"], drawdown_pct), 4)
        row["closed_trades"] += 1
        if net > 0:
            row["winning_trades"] += 1
            row["gross_profit_usd"] += net
        elif net < 0:
            row["losing_trades"] += 1
            row["gross_loss_usd"] += abs(net)
        else:
            row["breakeven_trades"] += 1
        row["net_pnl_usd"] = round(row["net_pnl_usd"] + net, 2)
        row["_r"].append(pnl_r)
        row["trades"].append({
            "strategy_id": strategy_id,
            "event_key": position["event_key"],
            "direction": position["direction"],
            "timeframe": position["timeframe"],
            "signal_at": position["source_bar_at"],
            "decision_at": position.get("decision_at"),
            "entry_at": position["entry_at"].isoformat(),
            "exit_at": exit_at.isoformat(),
            "entry_price": round(position["entry_price"], 5),
            "exit_price": round(exit_price, 5),
            "stop_loss": round(position["stop_loss"], 5),
            "take_profit": round(position["take_profit"], 5),
            "lots": round(position["lots"], 4),
            "risk_usd": round(risk_usd, 2),
            "gross_pnl_usd": round(gross, 2),
            "commission_usd": round(commission, 2),
            "net_pnl_usd": round(net, 2),
            "pnl_r": round(pnl_r, 5),
            "max_favourable_r": round(position["max_favourable_r"], 5),
            "max_adverse_r": round(position["max_adverse_r"], 5),
            "exit_reason": reason,
        })
        row["final_equity"] = row["_equity"]

    for index, bar in enumerate(m1):
        bar_at = _stamp(bar)
        opened = _number(bar, "open")
        high = _number(bar, "high")
        low = _number(bar, "low")
        close = _number(bar, "close")
        if bar_at is None or None in (opened, high, low, close):
            continue
        if not (low <= min(opened, close) <= max(opened, close) <= high):
            continue
        bar_end = bar_at + timedelta(minutes=1)
        day_key = bar_at.date().isoformat()
        for strategy_row in stats.values():
            strategy_row["_daily"].setdefault(day_key, {
                "start_equity": float(strategy_row["_equity"]),
                "net_pnl": 0.0,
            })

        # Fill signals generated at the preceding completed-bar timestamp.
        for strategy_id, candidate in list(pending.items()):
            row = stats[strategy_id]
            if strategy_id in open_positions or row["_halted"]:
                pending.pop(strategy_id, None)
                continue
            if spread_points > max_spread_points:
                row["spread_rejections"] += 1
                rejected_spread += 1
                pending.pop(strategy_id, None)
                continue
            equity = float(row["_equity"])
            if equity <= 0:
                row["_halted"] = True
                pending.pop(strategy_id, None)
                continue
            peak = max(float(row["_peak"]), equity)
            dd_pct = (peak - equity) / peak * 100.0 if peak > 0 else 0.0
            if dd_pct >= max_drawdown_pct:
                row["_halted"] = True
                pending.pop(strategy_id, None)
                continue

            day_state = row["_daily"].setdefault(day_key, {
                "start_equity": equity,
                "net_pnl": 0.0,
            })
            daily_limit = day_state["start_equity"] * max_daily_loss_pct / 100.0
            daily_loss_used = max(0.0, -float(day_state["net_pnl"]))

            direction = candidate["direction"]
            entry = opened + spread + slippage if direction == "buy" else opened - slippage
            stop_distance = abs(candidate["reference_entry"] - candidate["reference_stop"])
            target_distance = abs(candidate["reference_target"] - candidate["reference_entry"])
            if stop_distance <= 0 or target_distance <= 0:
                pending.pop(strategy_id, None)
                continue
            stop = entry - stop_distance if direction == "buy" else entry + stop_distance
            target = entry + target_distance if direction == "buy" else entry - target_distance
            risk_per_lot = stop_distance * contract_size
            risk_budget = equity * risk_per_trade_pct / 100.0
            raw_lots = risk_budget / risk_per_lot if risk_per_lot > 0 else 0.0
            lots = _floor_volume(raw_lots, lot_step, min_lot, max_lot)
            if lots < min_lot:
                row["minimum_lot_rejections"] += 1
                rejected_unexecutable += 1
                pending.pop(strategy_id, None)
                continue
            risk_usd = stop_distance * lots * contract_size
            margin_required = lots * entry * contract_size / leverage
            margin_limit = equity * max_total_exposure_pct / 100.0
            if margin_required > margin_limit:
                row["exposure_rejections"] += 1
                rejected_exposure += 1
                pending.pop(strategy_id, None)
                continue
            if risk_usd > risk_budget + 1e-8 or daily_loss_used + risk_usd > daily_limit:
                row["daily_risk_rejections"] += 1
                rejected_risk += 1
                pending.pop(strategy_id, None)
                continue

            open_positions[strategy_id] = {
                "strategy_id": strategy_id,
                "event_key": candidate["event_key"],
                "direction": direction,
                "timeframe": candidate["timeframe"],
                "source_bar_at": candidate["source_bar_at"],
                "decision_at": candidate.get("decision_at"),
                "entry_at": bar_at,
                "entry_price": entry,
                "stop_loss": stop,
                "take_profit": target,
                "risk_distance": stop_distance,
                "risk_usd": risk_usd,
                "lots": lots,
                "expires_at": candidate["expires_at"],
                "max_favourable_r": 0.0,
                "max_adverse_r": 0.0,
            }
            pending.pop(strategy_id, None)

        # Evaluate M1 extremes. If both barriers are touched in one bar, assume
        # the stop was hit first; this is deliberately conservative.
        for strategy_id, position in list(open_positions.items()):
            direction = position["direction"]
            risk = position["risk_distance"]
            if direction == "buy":
                # MT5 OHLC is bid-side: buy entry pays ask, but exits are already bid.
                bar_favourable = max(0.0, (high - position["entry_price"]) / risk)
                bar_adverse = max(0.0, (position["entry_price"] - low) / risk)
                stop_hit = low <= position["stop_loss"]
                target_hit = high >= position["take_profit"]
                open_gap_stop = opened <= position["stop_loss"]
                open_gap_target = opened >= position["take_profit"]
                if open_gap_stop:
                    exit_price = opened - slippage
                    reason = "stop_gap"
                elif open_gap_target:
                    exit_price = opened - slippage
                    reason = "target_gap"
                elif stop_hit:
                    exit_price = position["stop_loss"] - slippage
                    reason = "stop_loss"
                elif target_hit:
                    exit_price = position["take_profit"] - slippage
                    reason = "take_profit"
                else:
                    exit_price = None
                    reason = ""
            else:
                ask_high = high + spread
                ask_low = low + spread
                ask_open = opened + spread
                bar_favourable = max(0.0, (position["entry_price"] - ask_low) / risk)
                bar_adverse = max(0.0, (ask_high - position["entry_price"]) / risk)
                stop_hit = ask_high >= position["stop_loss"]
                target_hit = ask_low <= position["take_profit"]
                open_gap_stop = ask_open >= position["stop_loss"]
                open_gap_target = ask_open <= position["take_profit"]
                if open_gap_stop:
                    exit_price = ask_open + slippage
                    reason = "stop_gap"
                elif open_gap_target:
                    exit_price = ask_open + slippage
                    reason = "target_gap"
                elif stop_hit:
                    exit_price = position["stop_loss"] + slippage
                    reason = "stop_loss"
                elif target_hit:
                    exit_price = position["take_profit"] + slippage
                    reason = "take_profit"
                else:
                    exit_price = None
                    reason = ""

            position["max_favourable_r"] = max(position["max_favourable_r"], bar_favourable)
            position["max_adverse_r"] = max(position["max_adverse_r"], bar_adverse)
            expires_at = datetime.fromisoformat(position["expires_at"])
            if exit_price is None and bar_end >= expires_at:
                exit_price = close - slippage if direction == "buy" else close + spread + slippage
                reason = "time_expiry"
            if exit_price is not None:
                close_trade(strategy_id, position, exit_price, bar_end, reason)
                day_state = stats[strategy_id]["_daily"].setdefault(day_key, {
                    "start_equity": stats[strategy_id]["_equity"],
                    "net_pnl": 0.0,
                })
                day_state["net_pnl"] += stats[strategy_id]["trades"][-1]["net_pnl_usd"]
                if stats[strategy_id]["max_drawdown_pct"] >= max_drawdown_pct:
                    stats[strategy_id]["_halted"] = True
                del open_positions[strategy_id]

        # Scan only when a new M5 candle has completed; all higher timeframes
        # also close on M5 boundaries. Signals become pending for the next M1 bar.
        if int(bar_end.timestamp()) % 300 == 0:
            history: dict[str, list[Any]] = {}
            for timeframe in _TIMEFRAMES:
                period = SECONDS[timeframe]
                valid = [
                    item for item in source[timeframe]
                    if (_stamp(item) is not None and _stamp(item) + timedelta(seconds=period) <= bar_end)
                ]
                history[timeframe] = valid[-260:]
            brain_result = scan_strategy_brain(
                history,
                previous_state=brain_state,
                now=bar_end,
                spread_price=spread,
                max_scalp_spread_price=min(0.20, max(0.01, spread)),
            )
            brain_state = brain_result
            scan_calls += 1
            for event in brain_result.get("transitions", []):
                if not str(event.get("transition", "")).endswith("->TRIGGERED"):
                    continue
                strategy_id = str(event.get("strategy_id", ""))
                if strategy_id not in active_ids or strategy_id in open_positions or strategy_id in pending:
                    continue
                row = stats[strategy_id]
                source_at = _stamp({"timestamp": event.get("source_bar_at")})
                if source_at is None:
                    continue
                # The scanner is warmed with all earlier completed bars, but a
                # candidate can only enter the measured period when its decision
                # timestamp (the completed-bar boundary) is inside the window.
                if evaluation_start_at is not None and bar_end < evaluation_start_at:
                    continue
                if evaluation_end_at is not None and bar_end >= evaluation_end_at:
                    continue
                row["signals"] += 1
                period = SECONDS.get(str(event.get("timeframe", "")), 900)
                expires_at = source_at + timedelta(seconds=2 * period)
                ref_entry = _number(event, "reference_entry")
                ref_stop = _number(event, "reference_stop")
                ref_target = _number(event, "reference_target")
                direction = str(event.get("direction", "")).lower()
                if direction not in {"buy", "sell"} or None in (ref_entry, ref_stop, ref_target):
                    continue
                pending[strategy_id] = {
                    "event_key": str(event.get("event_key", "")),
                    "direction": direction,
                    "timeframe": str(event.get("timeframe", "")),
                    "source_bar_at": source_at.isoformat(),
                    "decision_at": bar_end.isoformat(),
                    "reference_entry": ref_entry,
                    "reference_stop": ref_stop,
                    "reference_target": ref_target,
                    "expires_at": expires_at.isoformat(),
                }

    # Signals discovered at the very end of the file cannot be filled because
    # no subsequent M1 bar exists. Keep them explicitly unfilled.
    pending_unfilled = len(pending)
    closed_total = 0
    for strategy_id, row in stats.items():
        trades = row["trades"]
        closed_total += len(trades)
        r_values = row["_r"]
        wins = row["winning_trades"]
        gross_loss = row["gross_loss_usd"]
        row["expectancy_r"] = round(sum(r_values) / len(r_values), 5) if r_values else None
        row["profit_factor"] = round(row["gross_profit_usd"] / gross_loss, 5) if gross_loss > 0 else None
        row["win_rate"] = round(wins / len(trades), 4) if trades else None
        row["gross_profit_usd"] = round(row["gross_profit_usd"], 2)
        row["gross_loss_usd"] = round(row["gross_loss_usd"], 2)
        row["final_equity"] = round(row["_equity"], 2)
        row["net_pnl_usd"] = round(row["net_pnl_usd"], 2)
        row["trade_count"] = len(trades)
        row["halted_by_drawdown"] = bool(row["_halted"])
        row["daily_loss_halted_days"] = sum(
            1 for day, values in row["_daily"].items()
            if float(values.get("net_pnl", 0.0)) <= -float(values.get("start_equity", initial_equity)) * max_daily_loss_pct / 100.0
        )
        for key in ("_equity", "_peak", "_daily", "_r", "_halted"):
            row.pop(key, None)

    first_at = _stamp(m1[0])
    last_at = _stamp(m1[-1])
    return {
        "symbol": "XAUUSD",
        "mode": "isolated_strategy_backtest",
        "research_only": True,
        "orders_submitted": False,
        "methodology": {
            "signal_source": "completed M5/M15/H1/H4/D1 MT5 OHLC via deterministic Strategy Brain",
            "entry": "next available M1 bar open; BUY pays ask, SELL receives bid",
            "exit": "M1 bid/ask OHLC with conservative stop-first ambiguity resolution",
            "costs": {
                "spread_points": spread_points,
                "point": point,
                "slippage_points_per_side": slippage_points,
                "commission_per_lot_round_turn": commission_per_lot,
            },
            "risk": {
                "risk_per_trade_pct": risk_per_trade_pct,
                "max_daily_loss_pct": max_daily_loss_pct,
                "max_drawdown_pct": max_drawdown_pct,
                "max_spread_points": max_spread_points,
                "max_total_exposure_pct": max_total_exposure_pct,
                "leverage": leverage,
                "minimum_lot": min_lot,
                "lot_step": lot_step,
            },
            "evaluation_window": {
                "start_inclusive": evaluation_start_at.isoformat() if evaluation_start_at else None,
                "end_exclusive": evaluation_end_at.isoformat() if evaluation_end_at else None,
            },
            "portfolio_assumption": "Each strategy is simulated independently with its own starting equity. Results are not a combined portfolio backtest.",
            "limitations": [
                "MT5 OHLC is treated as bid data.",
                "Static spread and slippage assumptions are applied; historical variable spread is unavailable in this replay.",
                "M1 OHLC cannot reconstruct the exact intrabar path; stop is assumed first when both stop and target are touched.",
                "No swaps, financing, partial fills, requotes, terminal outages or variable execution latency are modelled.",
                "Only the deterministic Strategy Brain rules are tested; the Groq analyst's subjective decisions are not backtested.",
            ],
        },
        "history": {
            "m1_candles": len(m1),
            "timeframe_candles": {tf: len(rows) for tf, rows in source.items()},
            "start": first_at.isoformat() if first_at else None,
            "end": last_at.isoformat() if last_at else None,
            "scan_cycles": scan_calls,
        },
        "summary": {
            "active_strategies": len(active_ids),
            "strategies_with_trades": sum(1 for row in stats.values() if row["closed_trades"]),
            "closed_trades_across_isolated_tests": closed_total,
            "unfilled_end_of_sample_signals": pending_unfilled,
            "minimum_lot_rejections": rejected_unexecutable,
            "daily_risk_rejections": rejected_risk,
            "spread_rejections": rejected_spread,
            "exposure_rejections": rejected_exposure,
        },
        "open_positions_at_end": list(open_positions.values()),
        "strategies": list(stats.values()),
    }
