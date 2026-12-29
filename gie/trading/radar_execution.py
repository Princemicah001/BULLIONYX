"""Deterministic conversion of Strategy Brain triggers into MT5 demo proposals.

Only fresh TRIGGERED radar candidates are converted. The returned proposal is
still passed through ExecutionEngine and the independent RiskEngine before any
broker order is submitted.
"""
from __future__ import annotations

import math
import uuid
from datetime import datetime, timezone
from typing import Any

from .broker import normalize_volume
from .types import (
    BrokerAccount,
    BrokerPrice,
    InstrumentSpec,
    SetupType,
    TradeDirection,
    TradeProposal,
    TradeSignal,
    TradeStatus,
)


def build_strategy_radar_proposal(
    *,
    candidate: dict[str, Any],
    account: BrokerAccount,
    spec: InstrumentSpec,
    price: BrokerPrice,
    settings,
    now: datetime | None = None,
) -> tuple[TradeProposal | None, str | None]:
    """Build a live-quote, 3R proposal from one deterministic radar trigger."""
    now = now or datetime.now(timezone.utc)
    if str(candidate.get("state", "")).upper() != "TRIGGERED":
        return None, "Only a completed-bar TRIGGERED candidate is executable."
    if str(candidate.get("data_source", "")).strip() != "MT5 broker XAUUSD completed OHLC":
        return None, "Candidate does not identify MT5 broker candles as its data source."
    if str(getattr(account, "currency", "")).upper() != "USD":
        return None, "Deterministic XAUUSD execution currently requires a USD-denominated account."
    risk_balance = float(account.balance)
    if not account.trade_allowed or float(account.equity) <= 0:
        return None, "MT5 account trading permission or positive equity is unavailable."
    if not math.isfinite(risk_balance) or risk_balance <= 0:
        return None, "Current MT5 account balance is unavailable for position-risk sizing."
    if str(getattr(spec, "symbol", "")).upper() != "XAUUSD" or not spec.trade_allowed:
        return None, "Broker instrument is not the permitted XAUUSD contract."
    if price.symbol.upper() != "XAUUSD" or price.is_stale(float(settings.max_tick_age_seconds), now=now):
        return None, "Current MT5 XAUUSD quote is stale or does not match the traded symbol."

    direction_text = str(candidate.get("direction", "")).strip().lower()
    if direction_text == "buy":
        direction = TradeDirection.BUY
        live_entry = float(price.ask)
    elif direction_text == "sell":
        direction = TradeDirection.SELL
        live_entry = float(price.bid)
    else:
        return None, "Candidate direction must be BUY or SELL."

    try:
        reference_entry = float(candidate["reference_entry"])
        stop_loss = float(candidate["reference_stop"])
        reference_target = float(candidate["reference_target"])
    except (KeyError, TypeError, ValueError):
        return None, "Candidate is missing a numeric reference entry, stop-loss, or target."
    if not all(math.isfinite(value) and value > 0 for value in (
        reference_entry, stop_loss, reference_target, live_entry
    )):
        return None, "Candidate contains an invalid or non-finite price."

    reference_risk = abs(reference_entry - stop_loss)
    if reference_risk <= 0:
        return None, "Candidate stop distance is zero."
    if direction == TradeDirection.BUY and reference_target <= reference_entry:
        return None, "BUY candidate reference target must be above its reference entry."
    if direction == TradeDirection.SELL and reference_target >= reference_entry:
        return None, "SELL candidate reference target must be below its reference entry."
    reference_reward = abs(reference_target - reference_entry)
    reference_rr = reference_reward / reference_risk
    if not math.isfinite(reference_rr) or reference_rr <= 0:
        return None, "Candidate reference reward/risk is invalid."
    if abs(live_entry - reference_entry) > reference_risk:
        return None, (
            f"Live price drifted more than 1R from the radar reference "
            f"({abs(live_entry - reference_entry):.2f} > {reference_risk:.2f}); candidate expired."
        )

    digits = max(0, int(spec.digits))
    point = float(spec.point or spec.tick_size or 0.01)
    entry = round(live_entry, digits)
    stop_loss = round(stop_loss, digits)
    if direction == TradeDirection.BUY and stop_loss >= entry:
        return None, "BUY candidate stop-loss is not below the live ask."
    if direction == TradeDirection.SELL and stop_loss <= entry:
        return None, "SELL candidate stop-loss is not above the live bid."

    stop_distance = abs(entry - stop_loss)
    minimum_rr = max(1.0, float(getattr(settings, "min_risk_reward_ratio", 1.5)))
    timeframe = str(candidate.get("timeframe", "H1")).upper()
    default_target_caps = {"M5": 1.50, "M15": 1.75, "H1": 2.00, "H4": 2.50}
    configured_target_cap = getattr(
        settings,
        f"autonomous_demo_target_rr_{timeframe.lower()}",
        default_target_caps.get(timeframe, 2.00),
    )
    try:
        target_rr_cap = float(configured_target_cap)
    except (TypeError, ValueError):
        target_rr_cap = default_target_caps.get(timeframe, 2.00)
    if not math.isfinite(target_rr_cap) or target_rr_cap < minimum_rr:
        target_rr_cap = max(minimum_rr, default_target_caps.get(timeframe, 2.00))
    if reference_rr + 1e-9 < minimum_rr:
        return None, (
            f"Strategy reference target offers only {reference_rr:.2f}R, "
            f"below the configured {minimum_rr:.2f}R minimum; target will not be stretched."
        )
    # Preserve the strategy's own target where it is nearer. Cap distant targets
    # by timeframe so a short M5/M15 setup is not converted into a long wait.
    selected_target_rr = min(reference_rr, target_rr_cap)
    target_distance = selected_target_rr * stop_distance
    raw_target = entry + target_distance if direction == TradeDirection.BUY else entry - target_distance
    take_profit = round(raw_target, digits)
    if direction == TradeDirection.BUY and take_profit < raw_target:
        take_profit = round(take_profit + point, digits)
    elif direction == TradeDirection.SELL and take_profit > raw_target:
        take_profit = round(take_profit - point, digits)

    # Normalize binary floating-point noise at broker price precision so exact\n    # timeframe caps remain exact (e.g. 2.50R does not become 2.500000000000018).\n    actual_rr = round(abs(take_profit - entry) / stop_distance, 8) if stop_distance > 0 else 0.0
    if actual_rr + 1e-9 < minimum_rr:
        return None, f"Rounded take-profit produces {actual_rr:.4f}R, below {minimum_rr:.2f}R."

    unit_value = (
        float(spec.tick_value) / float(spec.tick_size)
        if float(spec.tick_value) > 0 and float(spec.tick_size) > 0
        else float(spec.contract_size or 100.0)
    )
    if not math.isfinite(unit_value) or unit_value <= 0:
        return None, "Broker XAUUSD tick value/size is invalid; position risk cannot be priced."

    risk_cap_pct = float(settings.max_risk_per_trade_pct)
    risk_budget = risk_balance * risk_cap_pct / 100.0
    risk_per_lot = stop_distance * unit_value
    if not all(math.isfinite(value) and value > 0 for value in (
        risk_cap_pct, risk_budget, risk_per_lot
    )):
        return None, "Configured per-trade risk budget is zero or invalid."

    # Recalculate all volume ceilings for each fresh broker quote and account snapshot.
    risk_lot_ceiling = risk_budget / risk_per_lot
    if not math.isfinite(risk_lot_ceiling) or risk_lot_ceiling <= 0:
        return None, "Current balance cannot support a valid XAUUSD risk-based volume."

    free_margin = float(account.free_margin)
    if not math.isfinite(free_margin) or free_margin <= 0:
        return None, "Current MT5 free margin is unavailable for position sizing."
    utilization_pct = float(
        getattr(settings, "autonomous_demo_max_free_margin_utilization_pct", 80.0)
    )
    if not math.isfinite(utilization_pct) or utilization_pct <= 0:
        return None, "Configured free-margin utilization is zero or invalid."
    utilization_pct = min(utilization_pct, 80.0)
    margin_budget = free_margin * utilization_pct / 100.0

    leverage = float(account.leverage if account.leverage and account.leverage > 0 else 100.0)
    contract_size = float(spec.contract_size)
    if (
        not math.isfinite(leverage) or leverage <= 0
        or not math.isfinite(contract_size) or contract_size <= 0
    ):
        return None, "Broker leverage or XAUUSD contract size is invalid for margin sizing."
    margin_per_lot = entry * contract_size / leverage
    if not math.isfinite(margin_per_lot) or margin_per_lot <= 0:
        return None, "Estimated XAUUSD margin per lot is invalid."
    margin_lot_ceiling = margin_budget / margin_per_lot

    broker_lot_ceiling = float(spec.max_lot)
    if not math.isfinite(broker_lot_ceiling) or broker_lot_ceiling <= 0:
        return None, "Broker XAUUSD maximum volume is invalid."
    preferred_min_lot = max(
        float(spec.min_lot),
        float(getattr(settings, "autonomous_demo_preferred_min_lot", 0.10)),
    )
    if not math.isfinite(preferred_min_lot) or preferred_min_lot <= 0:
        preferred_min_lot = float(spec.min_lot)
    raw_lots = min(risk_lot_ceiling, margin_lot_ceiling, broker_lot_ceiling)
    # The proposal already uses the largest feasible volume. Explicitly retain
    # 0.10 lots as the preferred floor when every live ceiling supports it;
    # never force that floor above the balance-risk, free-margin, or broker cap.
    lots = normalize_volume(raw_lots, spec)
    preferred_min_lot_limiter = None
    if risk_lot_ceiling + 1e-9 < preferred_min_lot:
        preferred_min_lot_limiter = "per_trade_risk_budget"
    elif margin_lot_ceiling + 1e-9 < preferred_min_lot:
        preferred_min_lot_limiter = "live_free_margin"
    elif broker_lot_ceiling + 1e-9 < preferred_min_lot:
        preferred_min_lot_limiter = "broker_max_volume"
    elif lots + 1e-9 < preferred_min_lot:
        preferred_min_lot_limiter = "broker_volume_step"
    preferred_min_lot_met = lots + 1e-9 >= preferred_min_lot
    if lots < float(spec.min_lot):
        minimum_lot_risk = risk_per_lot * float(spec.min_lot)
        if risk_lot_ceiling <= min(margin_lot_ceiling, broker_lot_ceiling):
            return None, (
                f"Broker minimum volume {float(spec.min_lot):.2f} lots would risk "
                f"{minimum_lot_risk:.2f} USD, above the configured {risk_cap_pct:.2f}% "
                f"per-trade budget based on balance ({risk_budget:.2f} USD)."
            )
        return None, (
            f"Broker minimum volume {float(spec.min_lot):.2f} lots exceeds the "
            "available-margin or broker volume constraint."
        )
    risk_amount = round(lots * risk_per_lot, 2)
    if risk_amount > risk_budget + 0.01:
        return None, "Normalized broker volume would exceed the configured per-trade risk budget."

    setup_type = SetupType.SCALP if timeframe in {"M1", "M5"} else SetupType.SETUP
    strategy_id = str(candidate.get("strategy_id", "unknown")).upper()
    strategy_name = str(candidate.get("strategy", strategy_id))
    event_key = str(candidate.get("event_key", ""))
    rationale = str(candidate.get("rationale", "")).strip()
    reasoning = (
        f"Deterministic Strategy Brain {strategy_id} ({strategy_name}) {direction.value.upper()} "
        f"from a completed {timeframe} XAUUSD bar. {rationale} "
        f"Entry uses the current executable broker quote; stop retains the candidate's structural level; "
        f"target respects the strategy's {reference_rr:.2f}R reference and is capped at {selected_target_rr:.2f}R for {timeframe}. "
        f"Volume prefers {preferred_min_lot:.2f} lots only when live risk, margin, and broker limits permit it. No Groq/LLM decision was used."
    )
    evidence = [
        f"strategy_id={strategy_id}",
        f"event_key={event_key}",
        f"source_bar_at={candidate.get('source_bar_at')}",
        f"radar_reference_entry={reference_entry}",
        f"radar_reference_stop={stop_loss}",
        f"radar_reference_target={reference_target}",
        f"radar_reference_reward_risk={reference_rr:.4f}R",
        f"timeframe_target_cap={target_rr_cap:.4f}R",
        f"selected_target_reward_risk={selected_target_rr:.4f}R",
        f"live_executable_entry={entry}",
        f"deterministic_reward_risk={actual_rr:.4f}R",
        f"current_balance_risk_budget_usd={risk_budget:.2f}",
        f"risk_lot_ceiling={risk_lot_ceiling:.4f}",
        f"free_margin_budget_usd={margin_budget:.2f}",
        f"free_margin_lot_ceiling={margin_lot_ceiling:.4f}",
        f"broker_lot_ceiling={broker_lot_ceiling:.4f}",
        f"preferred_min_volume_lots={preferred_min_lot:.4f}",
        f"preferred_min_volume_met={preferred_min_lot_met}",
        f"preferred_min_volume_limiter={preferred_min_lot_limiter or 'none'}",
        f"selected_volume_lots={lots:.4f}",
        "source=MT5 broker XAUUSD completed OHLC",
    ]
    signal = TradeSignal(
        signal_id=f"radar-{uuid.uuid4().hex[:12]}",
        symbol="XAUUSD",
        direction=direction,
        entry_price=entry,
        stop_loss=stop_loss,
        take_profit=take_profit,
        confidence=0.0,
        reasoning=reasoning,
        evidence=evidence,
        technical_score=0.0,
        setup_type=setup_type,
        timeframe=timeframe,
        invalidation=str(candidate.get("invalidation") or "Structural stop-loss invalidates the candidate."),
        timestamp=now,
        source="strategy_brain",
    )
    proposal = TradeProposal(
        proposal_id=f"radar-prop-{uuid.uuid4().hex[:12]}",
        symbol="XAUUSD",
        direction=direction,
        entry_price=entry,
        stop_loss=stop_loss,
        take_profit=take_profit,
        position_size_lots=lots,
        risk_amount_usd=risk_amount,
        risk_reward_ratio=actual_rr,
        confidence=0.0,
        reasoning=reasoning,
        evidence=evidence,
        technical_signal=signal,
        fundamental_assessment=None,
        status=TradeStatus.PENDING_APPROVAL,
        setup_type=setup_type,
        timeframe=timeframe,
        invalidation=signal.invalidation,
        contract_size=float(spec.contract_size or 100.0),
        timestamp=now,
    )
    return proposal, None