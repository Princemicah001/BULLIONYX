"""Chronological, out-of-sample and walk-forward validation for XAUUSD strategies.

This module is research-only. It evaluates fixed Strategy Brain rules over
separate chronological windows, preserving earlier candle history solely for
indicator warm-up. It never promotes a strategy or authorises an order.
"""
from __future__ import annotations

import math
import random
from datetime import datetime, timedelta, timezone
from typing import Any

from .strategy_backtest import run_strategy_brain_backtest
from .strategy_brain import CATALOG


def _value(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def _timestamp(row: Any) -> datetime | None:
    raw = _value(row, "timestamp", _value(row, "time"))
    if raw is None:
        return None
    if not isinstance(raw, datetime):
        try:
            raw = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return None
    if raw.tzinfo is None:
        return raw.replace(tzinfo=timezone.utc)
    return raw.astimezone(timezone.utc)


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _trade_summary(
    replay: dict[str, Any],
    *,
    initial_equity: float,
) -> dict[str, dict[str, Any]]:
    """Reduce one isolated replay to compact, per-strategy window metrics."""
    by_id = {
        str(row.get("strategy_id", "")): row
        for row in (replay.get("strategies") or [])
        if isinstance(row, dict)
    }
    open_counts: dict[str, int] = {}
    for position in replay.get("open_positions_at_end") or []:
        if isinstance(position, dict):
            sid = str(position.get("strategy_id", ""))
            open_counts[sid] = open_counts.get(sid, 0) + 1

    output: dict[str, dict[str, Any]] = {}
    for definition in CATALOG:
        sid = str(definition["id"])
        raw = by_id.get(sid, {})
        trades = sorted(
            [row for row in (raw.get("trades") or []) if isinstance(row, dict)],
            key=lambda row: str(row.get("entry_at") or ""),
        )
        pnls = [_finite(row.get("net_pnl_usd")) for row in trades]
        r_values = [_finite(row.get("pnl_r")) for row in trades]
        wins = [value for value in pnls if value > 0]
        losses = [value for value in pnls if value < 0]
        equity = float(initial_equity)
        peak = equity
        max_drawdown_usd = 0.0
        max_drawdown_pct = 0.0
        for pnl in pnls:
            equity += pnl
            peak = max(peak, equity)
            drawdown = max(0.0, peak - equity)
            max_drawdown_usd = max(max_drawdown_usd, drawdown)
            if peak > 0:
                max_drawdown_pct = max(max_drawdown_pct, drawdown / peak * 100.0)

        count = len(trades)
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        output[sid] = {
            "strategy_id": sid,
            "name": definition["name"],
            "catalogue_status": definition["status"],
            "timeframe": definition["tf"],
            "signals": int(raw.get("signals") or 0),
            "closed_trades": count,
            "unresolved_positions_at_history_end": open_counts.get(sid, 0),
            "winning_trades": len(wins),
            "losing_trades": len(losses),
            "win_rate": round(len(wins) / count, 4) if count else None,
            "net_pnl_usd": round(sum(pnls), 2),
            "profit_factor": round(gross_profit / gross_loss, 5) if gross_loss > 0 else None,
            "expectancy_r": round(sum(r_values) / count, 5) if count else None,
            "max_drawdown_usd": round(max_drawdown_usd, 2),
            "max_drawdown_pct": round(max_drawdown_pct, 5),
            "initial_equity": round(float(initial_equity), 2),
            "final_equity": round(equity, 2),
            # Kept internally for Monte Carlo; not exposed in compact partition rows.
            "_trades": trades,
        }
    return output


def monte_carlo_trade_sequence(
    trades: list[dict[str, Any]],
    *,
    paths: int = 1000,
    risk_per_trade_pct: float = 0.25,
    seed: int = 20261227,
    drawdown_limit_pct: float = 2.0,
) -> dict[str, Any]:
    """Bootstrap closed OOS R-multiples to stress trade ordering, not market risk."""
    r_values = [
        _finite(row.get("pnl_r"), float("nan"))
        for row in trades
        if isinstance(row, dict)
    ]
    r_values = [value for value in r_values if math.isfinite(value)]
    if not r_values:
        return {
            "state": "no_closed_oos_trades",
            "paths": 0,
            "sample_trades": 0,
            "risk_per_trade_pct": risk_per_trade_pct,
            "return_p05_pct": None,
            "return_median_pct": None,
            "return_p95_pct": None,
            "probability_of_loss_pct": None,
            "probability_drawdown_breaches_limit_pct": None,
            "drawdown_limit_pct": drawdown_limit_pct,
        }

    generator = random.Random(int(seed))
    terminal_returns: list[float] = []
    max_drawdowns: list[float] = []
    sample_size = len(r_values)
    risk_fraction = float(risk_per_trade_pct) / 100.0
    for _ in range(int(paths)):
        equity = 1.0
        peak = 1.0
        max_drawdown = 0.0
        for r_multiple in generator.choices(r_values, k=sample_size):
            # R already includes the replay's modelled spread, slippage and commission.
            equity *= max(0.01, 1.0 + risk_fraction * r_multiple)
            peak = max(peak, equity)
            if peak > 0:
                max_drawdown = max(max_drawdown, (peak - equity) / peak * 100.0)
        terminal_returns.append((equity - 1.0) * 100.0)
        max_drawdowns.append(max_drawdown)

    terminal_returns.sort()
    max_drawdowns.sort()

    def percentile(values: list[float], p: float) -> float:
        index = min(len(values) - 1, max(0, int(round((len(values) - 1) * p))))
        return round(values[index], 5)

    return {
        "state": "bootstrap_sequence_stress_only",
        "paths": int(paths),
        "sample_trades": sample_size,
        "risk_per_trade_pct": float(risk_per_trade_pct),
        "return_p05_pct": percentile(terminal_returns, 0.05),
        "return_median_pct": percentile(terminal_returns, 0.50),
        "return_p95_pct": percentile(terminal_returns, 0.95),
        "probability_of_loss_pct": round(
            sum(value < 0 for value in terminal_returns) / len(terminal_returns) * 100.0, 3
        ),
        "probability_drawdown_breaches_limit_pct": round(
            sum(value > drawdown_limit_pct for value in max_drawdowns)
            / len(max_drawdowns) * 100.0,
            3,
        ),
        "drawdown_limit_pct": float(drawdown_limit_pct),
        "interpretation": (
            "Resamples the observed OOS trade R-multiples with replacement. "
            "It does not create new market evidence or model correlation, gaps, "
            "changing volatility, intraday clustering or execution outages."
        ),
    }


def run_strategy_validation(
    candles: dict[str, list[Any]],
    *,
    initial_equity: float = 1000.0,
    risk_per_trade_pct: float = 0.25,
    min_oos_trades: int = 30,
    monte_carlo_paths: int = 1000,
    random_seed: int = 20261227,
    walk_forward_train_hours: float = 24.0,
    walk_forward_test_hours: float = 12.0,
    walk_forward_step_hours: float = 12.0,
    replay_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate chronological partitions and rolling, fixed-rule test windows.

    Earlier candles remain available to the strategy scanner for warm-up, but
    entries are accepted only when their completed-bar decision time is inside
    the measured window. A trade opened inside a window is allowed to resolve
    using later candles; it is attributed to its entry window.
    """
    if not math.isfinite(float(initial_equity)) or initial_equity <= 0:
        raise ValueError("initial_equity must be a finite positive number")
    if not math.isfinite(float(risk_per_trade_pct)) or not 0 < risk_per_trade_pct <= 5:
        raise ValueError("risk_per_trade_pct must be greater than 0 and no more than 5")
    if int(min_oos_trades) < 1:
        raise ValueError("min_oos_trades must be positive")
    if not 100 <= int(monte_carlo_paths) <= 10000:
        raise ValueError("monte_carlo_paths must be between 100 and 10000")
    if not all(
        math.isfinite(float(value)) and float(value) > 0
        for value in (walk_forward_train_hours, walk_forward_test_hours, walk_forward_step_hours)
    ):
        raise ValueError("Walk-forward durations must be finite positive hours")

    m1_rows = [
        row for row in (candles.get("M1") or [])
        if _timestamp(row) is not None
    ]
    m1_rows.sort(key=lambda row: _timestamp(row))
    if len(m1_rows) < 30:
        raise ValueError("At least 30 timestamped M1 candles are required for chronological validation")
    m1_stamps = [_timestamp(row) for row in m1_rows]
    if any(right <= left for left, right in zip(m1_stamps, m1_stamps[1:])):
        raise ValueError("M1 validation candles contain duplicate or non-monotonic timestamps")

    first_at = m1_stamps[0]
    sample_end = m1_stamps[-1] + timedelta(minutes=1)
    total_seconds = (sample_end - first_at).total_seconds()
    if total_seconds < 1800:
        raise ValueError("M1 history must span at least 30 minutes")

    train_end = first_at + timedelta(seconds=total_seconds * 0.60)
    validation_end = first_at + timedelta(seconds=total_seconds * 0.80)
    windows = [
        ("in_sample", first_at, train_end),
        ("validation", train_end, validation_end),
        ("out_of_sample", validation_end, sample_end),
    ]

    options = dict(replay_options or {})
    for reserved in ("initial_equity", "risk_per_trade_pct", "evaluation_start", "evaluation_end"):
        options.pop(reserved, None)

    def run_window(start: datetime, end: datetime) -> dict[str, Any]:
        return run_strategy_brain_backtest(
            candles,
            initial_equity=float(initial_equity),
            risk_per_trade_pct=float(risk_per_trade_pct),
            evaluation_start=start,
            evaluation_end=end,
            **options,
        )

    partition_internal: dict[str, dict[str, dict[str, Any]]] = {}
    partition_reports: dict[str, dict[str, Any]] = {}
    for name, start, end in windows:
        replay = run_window(start, end)
        summaries = _trade_summary(replay, initial_equity=float(initial_equity))
        partition_internal[name] = summaries
        partition_reports[name] = {
            "window": {
                "start_inclusive": start.isoformat(),
                "end_exclusive": end.isoformat(),
                "duration_hours": round((end - start).total_seconds() / 3600.0, 3),
            },
            "strategies": [
                {key: value for key, value in row.items() if key != "_trades"}
                for row in summaries.values()
            ],
            "history_end_open_positions": len(replay.get("open_positions_at_end") or []),
            "unfilled_signals": int((replay.get("summary") or {}).get("unfilled_end_of_sample_signals", 0)),
        }

    # Rolling evaluation windows. The preceding history is available to warm up
    # indicators; fixed catalogue rules are not optimised or fitted in-sample.
    train_delta = timedelta(hours=float(walk_forward_train_hours))
    test_delta = timedelta(hours=float(walk_forward_test_hours))
    step_delta = timedelta(hours=float(walk_forward_step_hours))
    fold_start = first_at + train_delta
    folds_by_strategy: dict[str, list[dict[str, Any]]] = {str(row["id"]): [] for row in CATALOG}
    fold_count = 0
    max_folds = 20
    while fold_start + test_delta <= sample_end and fold_count < max_folds:
        fold_end = fold_start + test_delta
        replay = run_window(fold_start, fold_end)
        summaries = _trade_summary(replay, initial_equity=float(initial_equity))
        fold_id = f"WF{fold_count + 1:02d}"
        for sid, summary in summaries.items():
            folds_by_strategy[sid].append({
                "fold_id": fold_id,
                "training_history_start": (fold_start - train_delta).isoformat(),
                "training_history_end": fold_start.isoformat(),
                "test_start": fold_start.isoformat(),
                "test_end": fold_end.isoformat(),
                "closed_trades": summary["closed_trades"],
                "net_pnl_usd": summary["net_pnl_usd"],
                "expectancy_r": summary["expectancy_r"],
                "profit_factor": summary["profit_factor"],
                "max_drawdown_pct": summary["max_drawdown_pct"],
            })
        fold_count += 1
        fold_start += step_delta

    out_of_sample = partition_internal["out_of_sample"]
    validation = partition_internal["validation"]
    strategies: list[dict[str, Any]] = []
    for definition in CATALOG:
        sid = str(definition["id"])
        train_row = partition_internal["in_sample"][sid]
        validation_row = validation[sid]
        oos_row = out_of_sample[sid]
        fold_rows = folds_by_strategy[sid]
        tested_folds = [row for row in fold_rows if row["closed_trades"] > 0 and row["expectancy_r"] is not None]
        positive_folds = sum(1 for row in tested_folds if float(row["expectancy_r"]) > 0)
        stability = positive_folds / len(tested_folds) if tested_folds else None
        oos_trades = oos_row["_trades"]
        oos_count = oos_row["closed_trades"]

        if definition["status"] != "active":
            evidence_state = "catalogue_not_active"
        elif oos_count < int(min_oos_trades):
            evidence_state = "insufficient_oos_sample"
        elif (
            oos_row["expectancy_r"] is not None
            and oos_row["expectancy_r"] > 0
            and oos_row["profit_factor"] is not None
            and oos_row["profit_factor"] > 1.0
            and stability is not None
            and stability >= 0.60
        ):
            evidence_state = "positive_research_evidence_requires_demo"
        else:
            evidence_state = "not_supported_by_current_validation"

        strategies.append({
            "strategy_id": sid,
            "name": definition["name"],
            "catalogue_status": definition["status"],
            "timeframe": definition["tf"],
            "evidence_state": evidence_state,
            "promotion_eligible": False,
            "promotion_note": "No automatic promotion; independent review and demo forward validation remain mandatory.",
            "in_sample": {key: value for key, value in train_row.items() if key != "_trades"},
            "validation": {key: value for key, value in validation_row.items() if key != "_trades"},
            "out_of_sample": {key: value for key, value in oos_row.items() if key != "_trades"},
            "walk_forward": {
                "fold_count": len(fold_rows),
                "tested_folds_with_trades": len(tested_folds),
                "positive_expectancy_fold_ratio": round(stability, 4) if stability is not None else None,
                "folds": fold_rows,
                "evaluation_state": "fixed_rule_rolling_test_not_parameter_optimisation",
            },
            "monte_carlo": monte_carlo_trade_sequence(
                oos_trades,
                paths=int(monte_carlo_paths),
                risk_per_trade_pct=float(risk_per_trade_pct),
                seed=int(random_seed) + int(sid[1:]),
            ),
            "minimum_oos_sample": int(min_oos_trades),
        })

    active_rows = [row for row in strategies if row["catalogue_status"] == "active"]
    return {
        "symbol": "XAUUSD",
        "mode": "chronological_strategy_validation",
        "research_only": True,
        "orders_submitted": False,
        "promotion_performed": False,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "history": {
            "m1_candles": len(m1_rows),
            "start": first_at.isoformat(),
            "end_exclusive": sample_end.isoformat(),
            "duration_hours": round(total_seconds / 3600.0, 3),
            "other_timeframe_candles": {
                timeframe: len(rows or [])
                for timeframe, rows in candles.items()
                if timeframe != "M1"
            },
        },
        "methodology": {
            "chronological_partitions": {
                "in_sample_pct": 60,
                "validation_pct": 20,
                "untouched_out_of_sample_pct": 20,
                "partition_basis": "time ordered by M1 history; entry decision time determines attribution",
            },
            "indicator_warmup": (
                "Earlier completed candles remain available to warm indicators. "
                "New candidate entries are accepted only when the scanner decision time "
                "falls inside the selected evaluation window."
            ),
            "walk_forward": {
                "training_history_hours": float(walk_forward_train_hours),
                "test_hours": float(walk_forward_test_hours),
                "step_hours": float(walk_forward_step_hours),
                "maximum_folds": max_folds,
                "parameter_fitting": False,
                "description": (
                    "Fixed catalogue rules are replayed in rolling test windows. "
                    "The preceding window is historical context only; no strategy "
                    "parameters are fitted or selected."
                ),
            },
            "monte_carlo": (
                "Bootstrap resampling of the untouched OOS trade R-multiple sequence. "
                "It stresses order sensitivity only and is not extra market evidence."
            ),
            "limitations": [
                "The deterministic Strategy Brain is tested; the Groq analyst's decisions are not replayed.",
                "Macro, news and scheduled-event rules requiring external point-in-time inputs are not eligible for promotion.",
                "Static spread, configured slippage and commission assumptions inherit the underlying replay limitations.",
                "M1 OHLC cannot reconstruct exact intrabar paths; stop-first handling remains conservative.",
                "Monte Carlo resampling does not model strategy correlation, changing market regimes, gaps, swaps or outages.",
                "Partition exits may occur after the entry window; trades are attributed by entry window and use later candles only to resolve that already-open trade.",
                "A positive OOS result or Monte Carlo outcome is not proof of future profitability.",
            ],
        },
        "summary": {
            "catalogue_strategies": len(strategies),
            "active_strategies": len(active_rows),
            "active_with_minimum_oos_sample": sum(
                1 for row in active_rows
                if row["out_of_sample"]["closed_trades"] >= int(min_oos_trades)
            ),
            "positive_research_evidence": sum(
                1 for row in active_rows
                if row["evidence_state"] == "positive_research_evidence_requires_demo"
            ),
            "walk_forward_folds": fold_count,
            "minimum_oos_sample": int(min_oos_trades),
        },
        "partitions": partition_reports,
        "strategies": strategies,
        "warnings": [
            "Research output only; no order, promotion, risk-limit or autonomous-execution controls are changed.",
            "Insufficient sample size is reported as insufficient, never as a strategy failure or success.",
        ],
    }
