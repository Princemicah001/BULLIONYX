"""Strategy-specific outcome attribution and evidence summaries.

Attribution is deliberately conservative: when a trade was submitted while one
or more Strategy Brain candidates were present in the analyst's evidence, the
closed outcome is recorded as context-linked to those candidates. This is
co-occurrence, not proof that a particular strategy caused the trade or result.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any, Iterable

_STRATEGY_ID = re.compile(
    r"\b(?:S(?:0[1-9]|1[0-9]|2[0-7])|"
    r"CB0[1-4]_(?:PIN_BAR|ENGULFING|INSIDE_FALSE_BREAK|INSIDE_BREAKOUT)_(?:M5|M15|H1))\b"
)
ATTRIBUTION_MODEL = "strategy_context_co_occurrence"
DEFAULT_MIN_SAMPLE_SIZE = 30


def _value(record: Any, key: str, default: Any = None) -> Any:
    if isinstance(record, dict):
        return record.get(key, default)
    return getattr(record, key, default)


def _enum_value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip().lower()


def _metadata(record: Any) -> dict[str, Any]:
    value = _value(record, "metadata", {})
    return value if isinstance(value, dict) else {}


def extract_strategy_ids(value: Any) -> list[str]:
    """Extract stable S01-S27 identifiers from evidence or metadata."""
    found: set[str] = set()

    def visit(item: Any) -> None:
        if item is None:
            return
        if isinstance(item, dict):
            for key in ("strategy_context_ids", "strategy_ids", "strategy_id", "evidence"):
                if key in item:
                    visit(item[key])
            return
        if isinstance(item, (list, tuple, set)):
            for child in item:
                visit(child)
            return
        found.update(_STRATEGY_ID.findall(str(item).upper()))

    visit(value)
    return sorted(found)


def build_strategy_performance(
    records: Iterable[Any],
    *,
    min_sample_size: int = DEFAULT_MIN_SAMPLE_SIZE,
    catalogue: Iterable[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build context-attributed results for all catalogue strategies.

    Closed-trade P/L is split equally across the strategy IDs present in the
    trade's stored evidence. This prevents a multi-candidate trade from
    multiplying aggregate P/L. Trade counts and R multiples remain context
    observations and must not be interpreted as causal per-strategy results.
    """
    if catalogue is None:
        from .strategy_brain import CATALOG
        from .candle_intelligence import CANDLE_STRATEGY_CATALOG
        catalogue = [*CATALOG, *CANDLE_STRATEGY_CATALOG.values()]

    definitions = list(catalogue)
    known_ids = {str(row.get("id", "")).upper() for row in definitions}
    stats: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "closed_trades": 0,
        "winning_trades": 0,
        "losing_trades": 0,
        "breakeven_trades": 0,
        "allocated_net_pnl_usd": 0.0,
        "gross_profit_usd": 0.0,
        "gross_loss_usd": 0.0,
        "r_multiples": [],
    })

    for record in records:
        symbol = str(_value(record, "symbol", "") or "").upper().replace("/", "")
        if symbol and not symbol.startswith("XAUUSD"):
            continue
        if _enum_value(_value(record, "status")) != "closed":
            continue

        raw_pnl = _value(record, "pnl_usd")
        try:
            pnl = float(raw_pnl)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(pnl):
            continue

        meta = _metadata(record)
        evidence = meta.get("evidence", _value(record, "evidence", []))
        explicit = meta.get("strategy_context_ids", meta.get("strategy_ids", []))
        ids = sorted(set(extract_strategy_ids([explicit, evidence])) & known_ids)
        if not ids:
            continue

        weight = 1.0 / len(ids)
        raw_risk = _value(record, "risk_amount_usd", 0.0)
        try:
            risk = float(raw_risk or 0.0)
        except (TypeError, ValueError):
            risk = 0.0
        r_multiple = pnl / risk if math.isfinite(risk) and risk > 0 else None

        for strategy_id in ids:
            row = stats[strategy_id]
            row["closed_trades"] += 1
            row["allocated_net_pnl_usd"] += pnl * weight
            if pnl > 0:
                row["winning_trades"] += 1
                row["gross_profit_usd"] += pnl * weight
            elif pnl < 0:
                row["losing_trades"] += 1
                row["gross_loss_usd"] += abs(pnl) * weight
            else:
                row["breakeven_trades"] += 1
            if r_multiple is not None:
                row["r_multiples"].append(r_multiple)

    output: list[dict[str, Any]] = []
    sample_floor = max(1, int(min_sample_size))
    for definition in definitions:
        strategy_id = str(definition.get("id", "")).upper()
        raw = stats.get(strategy_id, {})
        count = int(raw.get("closed_trades", 0))
        wins = int(raw.get("winning_trades", 0))
        gross_profit = float(raw.get("gross_profit_usd", 0.0))
        gross_loss = float(raw.get("gross_loss_usd", 0.0))
        r_values = list(raw.get("r_multiples", []))
        expectancy_r = sum(r_values) / len(r_values) if r_values else None
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else None
        sample_sufficient = count >= sample_floor
        active = str(definition.get("status", "")).lower() == "active"
        positive_observed = (
            sample_sufficient
            and expectancy_r is not None
            and expectancy_r > 0
            and profit_factor is not None
            and profit_factor > 1.0
        )
        if count < 1:
            performance_state = "no_attributed_outcomes"
        elif not sample_sufficient:
            performance_state = "insufficient_sample"
        elif positive_observed:
            performance_state = "positive_observed_not_validated"
        else:
            performance_state = "negative_or_inconclusive"

        output.append({
            "strategy_id": strategy_id,
            "name": str(definition.get("name", strategy_id)),
            "catalogue_status": str(definition.get("status", "unknown")),
            "timeframe": str(definition.get("tf", "")),
            "closed_trades": count,
            "winning_trades": wins,
            "losing_trades": int(raw.get("losing_trades", 0)),
            "breakeven_trades": int(raw.get("breakeven_trades", 0)),
            "win_rate": round(wins / count, 4) if count else None,
            "allocated_net_pnl_usd": round(float(raw.get("allocated_net_pnl_usd", 0.0)), 2),
            "gross_profit_usd": round(gross_profit, 2),
            "gross_loss_usd": round(gross_loss, 2),
            "profit_factor": round(profit_factor, 4) if profit_factor is not None else None,
            "expectancy_r": round(expectancy_r, 4) if expectancy_r is not None else None,
            "average_r": round(expectancy_r, 4) if expectancy_r is not None else None,
            "r_sample_count": len(r_values),
            "minimum_sample_size": sample_floor,
            "sample_sufficient": sample_sufficient,
            "performance_state": performance_state,
            "eligible_for_adaptive_preference": bool(active and positive_observed),
            "attribution_model": ATTRIBUTION_MODEL,
        })
    return output


def rank_strategy_candidates(
    candidates: Iterable[dict[str, Any]],
    performance_by_id: dict[str, dict[str, Any]],
    *,
    min_sample_size: int = DEFAULT_MIN_SAMPLE_SIZE,
) -> list[dict[str, Any]]:
    """Enrich and order candidates using observed outcomes, without gating trades.

    An unproven strategy receives a neutral score. Historical context is only
    allowed to adjust ranking after the minimum sample threshold is reached.
    The returned score is a ranking aid, not a win probability.
    """
    ranked: list[dict[str, Any]] = []
    floor = max(1, int(min_sample_size))
    for candidate in candidates:
        item = dict(candidate)
        strategy_id = str(item.get("strategy_id", "")).upper()
        perf = performance_by_id.get(strategy_id)
        if not isinstance(perf, dict) or int(perf.get("closed_trades", 0) or 0) < floor:
            state = "unproven"
            score = 50.0
        else:
            expectancy = perf.get("expectancy_r")
            profit_factor = perf.get("profit_factor")
            try:
                expectancy_value = float(expectancy)
                pf_value = float(profit_factor)
            except (TypeError, ValueError):
                expectancy_value = 0.0
                pf_value = 0.0
            if expectancy_value > 0 and pf_value > 1.0:
                state = "positive_observed_not_validated"
                score = 50.0 + min(20.0, expectancy_value * 10.0) + min(10.0, (pf_value - 1.0) * 5.0)
            else:
                state = "negative_or_inconclusive"
                score = 40.0 + max(-10.0, min(0.0, expectancy_value * 5.0))
        item["performance_evidence"] = {
            "state": state,
            "closed_trades": int(perf.get("closed_trades", 0) or 0) if isinstance(perf, dict) else 0,
            "win_rate": perf.get("win_rate") if isinstance(perf, dict) else None,
            "expectancy_r": perf.get("expectancy_r") if isinstance(perf, dict) else None,
            "profit_factor": perf.get("profit_factor") if isinstance(perf, dict) else None,
            "minimum_sample_size": floor,
            "ranking_score": round(score, 2),
            "is_win_probability": False,
            "source_model": str(perf.get("model", "executed_trade_context_co_occurrence")) if isinstance(perf, dict) else "unproven",
            "attribution_model": str(perf.get("model", ATTRIBUTION_MODEL)) if isinstance(perf, dict) else ATTRIBUTION_MODEL,
        }
        ranked.append(item)
    ranked.sort(
        key=lambda row: (
            -float(row.get("performance_evidence", {}).get("ranking_score", 50.0)),
            str(row.get("source_bar_at", "")),
        )
    )
    return ranked
