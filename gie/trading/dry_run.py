"""Read-only broker-to-risk dry-run pipeline.

This module intentionally has no dependency on ExecutionEngine. It retrieves
broker state, validates data quality, asks DecisionEngine for proposals, and
runs a second deterministic risk check. It never submits, modifies, closes or
cancels a broker order and never persists proposals or trade records.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ..config import get_settings
from .broker import Broker, BrokerError, create_broker, timeframe_to_minutes
from .decision import DecisionEngine
from .journal import TradeJournal
from .risk import RiskEngine
from .types import SetupType, TradeDirection, TradeStatus


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _age_seconds(dt: datetime, now: datetime) -> float:
    return (_aware(now) - _aware(dt)).total_seconds()


def _account_payload(account) -> dict[str, Any]:
    login = str(account.login)
    return {
        "login_suffix": login[-4:],
        "server": account.server,
        "currency": account.currency,
        "balance": round(float(account.balance), 2),
        "equity": round(float(account.equity), 2),
        "margin": round(float(account.margin), 2),
        "free_margin": round(float(account.free_margin), 2),
        "leverage": account.leverage,
        "trade_allowed": bool(account.trade_allowed),
    }


def _candle_quality(candles, timeframe: str, minimum: int, now: datetime, max_age_seconds: float) -> dict[str, Any]:
    issues: list[str] = []
    count = len(candles)
    latest = candles[-1].timestamp if candles else None

    if count < minimum:
        issues.append(f"Insufficient {timeframe} candles: {count} available, {minimum} required")

    previous = None
    for index, candle in enumerate(candles):
        ts = _aware(candle.timestamp)
        if previous is not None and ts <= previous:
            issues.append(f"{timeframe} candle timestamps are not strictly increasing")
            break
        previous = ts
        if (
            candle.open <= 0
            or candle.high <= 0
            or candle.low <= 0
            or candle.close <= 0
            or candle.high < max(candle.open, candle.close, candle.low)
            or candle.low > min(candle.open, candle.close, candle.high)
        ):
            issues.append(f"Invalid OHLC values in {timeframe} candle at index {index}")
            break

    age = _age_seconds(latest, now) if latest else None
    if age is not None and age < -5:
        issues.append(f"Latest {timeframe} candle timestamp is in the future")
    elif age is not None and age > max_age_seconds:
        issues.append(
            f"Stale {timeframe} candles: latest is {age:.0f}s old "
            f"(maximum {max_age_seconds:.0f}s)"
        )

    return {
        "timeframe": timeframe,
        "count": count,
        "minimum_required": minimum,
        "latest_candle": _aware(latest).isoformat() if latest else None,
        "age_seconds": round(age, 1) if age is not None else None,
        "max_age_seconds": round(max_age_seconds, 1),
        "passed": not issues,
        "issues": issues,
    }


def _risk_payload(result) -> dict[str, Any]:
    return {
        "passed": bool(result.passed),
        "violations": list(result.violations),
        "warnings": list(result.warnings),
        "max_position_size_lots": result.max_position_size_lots,
        "adjusted_position_size_lots": result.adjusted_position_size_lots,
        "risk_amount_usd": result.risk_amount_usd,
        "daily_loss_used_usd": result.daily_loss_used_usd,
        "daily_loss_limit_usd": result.daily_loss_limit_usd,
        "exposure_used_usd": result.exposure_used_usd,
        "exposure_limit_usd": result.exposure_limit_usd,
        "open_positions_count": result.open_positions_count,
        "max_positions": result.max_positions,
        "current_drawdown_pct": result.current_drawdown_pct,
        "max_drawdown_pct": result.max_drawdown_pct,
    }


class DryRunEngine:
    """One-shot, read-only analysis against a verified MT5 demo connection."""

    def __init__(
        self,
        broker: Broker | None = None,
        journal: TradeJournal | None = None,
        settings=None,
    ):
        self.settings = settings or get_settings()
        if str(self.settings.broker_type).lower() != "mt5_demo":
            raise BrokerError(
                "Read-only MT5 dry run requires BROKER_TYPE=mt5_demo. "
                "Live and mock routing are not accepted by this command."
            )
        # create_broker('mt5_demo') constructs MT5Broker in demo-only mode.
        self.broker = broker or create_broker("mt5_demo", symbol=self.settings.mt5_symbol)
        self.journal = journal or TradeJournal()
        self.risk = RiskEngine(self.settings)

    async def run(self, symbol: str | None = None, mode: str = "both") -> dict[str, Any]:
        mode = (mode or "both").lower()
        if mode not in {"setup", "scalp", "both"}:
            raise ValueError("mode must be one of: setup, scalp, both")

        trade_symbol = symbol or self.settings.mt5_symbol
        was_connected = await self.broker.is_connected()
        if not was_connected:
            await self.broker.connect()

        try:
            now = datetime.now(timezone.utc)
            account = await self.broker.get_account()
            quote = await self.broker.get_price(trade_symbol)
            spec = await self.broker.get_instrument_spec(trade_symbol)
            positions_before = await self.broker.get_positions()
            orders_before = await self.broker.get_orders(trade_symbol)

            # MT5Broker sets demo_only=True and _backend only after its
            # connect routine positively verifies ACCOUNT_TRADE_MODE_DEMO.
            demo_verified = bool(
                getattr(self.broker, "demo_only", False)
                and getattr(self.broker, "_backend", None)
            )
            quote_age = _age_seconds(quote.timestamp, now)
            quote_issues: list[str] = []
            if quote.bid <= 0 or quote.ask <= 0 or quote.ask < quote.bid:
                quote_issues.append("Broker returned an invalid bid/ask quote")
            if quote_age < -5:
                quote_issues.append("Broker quote timestamp is in the future")
            elif quote_age > float(self.settings.max_tick_age_seconds):
                quote_issues.append(
                    f"Broker quote is stale: {quote_age:.1f}s "
                    f"(maximum {self.settings.max_tick_age_seconds:.1f}s)"
                )

            stored_peak = float(self.journal.get_state("peak_equity", 0.0) or 0.0)
            daily_loss = await self.journal.get_daily_loss_usd()
            kill_switch_active = bool(
                self.settings.emergency_shutdown
                or self.journal.get_state("emergency_shutdown", False)
            )

            global_issues: list[str] = []
            if kill_switch_active:
                global_issues.append("Emergency kill switch is active")
            if not demo_verified:
                global_issues.append("MT5 demo-only connection could not be verified")
            if str(account.currency).upper() != "USD":
                global_issues.append(
                    f"Account currency is {account.currency}; risk sizing currently assumes USD"
                )
            if not account.trade_allowed:
                global_issues.append("Broker account trading permission is disabled")
            if not spec.trade_allowed:
                global_issues.append(f"Broker reports trading disabled for {trade_symbol}")
            global_issues.extend(quote_issues)

            # Fetch MT5 bars explicitly. Missing/old broker bars block evaluation;
            # the strategy's PostgreSQL fallback is not allowed to mask that gap.
            targets = (
                [SetupType.SETUP, SetupType.SCALP]
                if mode == "both"
                else [SetupType.SETUP if mode == "setup" else SetupType.SCALP]
            )
            timeframe_requirements: dict[str, int] = {}
            for target in targets:
                if target == SetupType.SETUP:
                    entry_tf = self.settings.setup_entry_timeframe
                    trend_tfs = list(self.settings.setup_trend_timeframes)
                else:
                    entry_tf = self.settings.scalp_entry_timeframe
                    trend_tfs = list(self.settings.scalp_trend_timeframes)
                timeframe_requirements[entry_tf] = max(timeframe_requirements.get(entry_tf, 0), 60)
                for tf in trend_tfs:
                    timeframe_requirements[tf] = max(timeframe_requirements.get(tf, 0), 50)

            candle_snapshot: dict[str, list] = {}
            data_quality: dict[str, dict[str, Any]] = {}
            for tf, minimum in timeframe_requirements.items():
                bars = await self.broker.get_candles(trade_symbol, timeframe=tf, count=200)
                candle_snapshot[tf] = bars
                max_age = max(
                    float(self.settings.max_tick_age_seconds) * 2.0,
                    timeframe_to_minutes(tf) * 60.0 * 3.0,
                )
                data_quality[tf] = _candle_quality(bars, tf, minimum, now, max_age)

            engine = DecisionEngine(
                broker=self.broker,
                # Supplying no journal prevents this analysis pass from writing
                # peak-equity state or proposals. We apply the journal's
                # read-only daily-loss and peak-equity values below.
                journal=None,
                settings=self.settings,
            )

            proposal_results: list[dict[str, Any]] = []
            for target in targets:
                if target == SetupType.SETUP:
                    entry_tf = self.settings.setup_entry_timeframe
                    trend_tfs = list(self.settings.setup_trend_timeframes)
                else:
                    entry_tf = self.settings.scalp_entry_timeframe
                    trend_tfs = list(self.settings.scalp_trend_timeframes)

                missing = [
                    tf for tf in [entry_tf, *trend_tfs]
                    if tf not in data_quality or not data_quality[tf]["passed"]
                ]
                if missing or global_issues:
                    proposal_results.append({
                        "setup_type": target.value,
                        "timeframe": entry_tf,
                        "decision": "blocked",
                        "direction": TradeDirection.NO_TRADE.value,
                        "reasoning": "Required broker data or account safety checks did not pass",
                        "blocked_by": list(global_issues) + [
                            issue
                            for tf in missing
                            for issue in data_quality[tf]["issues"]
                        ],
                    })
                    continue

                proposal = await engine.evaluate_market(
                    setup_type=target,
                    symbol=trade_symbol,
                    persist=False,
                    broker_candles=candle_snapshot,
                )
                if proposal.direction not in (TradeDirection.BUY, TradeDirection.SELL):
                    proposal_results.append({
                        "proposal_id": proposal.proposal_id,
                        "setup_type": proposal.setup_type.value,
                        "timeframe": proposal.timeframe,
                        "direction": proposal.direction.value,
                        "decision": "no_trade",
                        "status": proposal.status.value,
                        "confidence": proposal.confidence,
                        "risk_reward_ratio": proposal.risk_reward_ratio,
                        "reasoning": proposal.reasoning,
                        "rejection_reason": proposal.rejection_reason,
                        "evidence": proposal.evidence,
                    })
                    continue

                # Re-check against a newly fetched executable-side quote. This
                # catches drift during analysis and feeds the spread/slippage
                # gates from the risk engine.
                current_quote = await self.broker.get_price(trade_symbol)
                current_age = _age_seconds(current_quote.timestamp, datetime.now(timezone.utc))
                if current_age < -5 or current_age > float(self.settings.max_tick_age_seconds):
                    proposal_results.append({
                        "proposal_id": proposal.proposal_id,
                        "setup_type": proposal.setup_type.value,
                        "timeframe": proposal.timeframe,
                        "direction": proposal.direction.value,
                        "decision": "blocked",
                        "reasoning": proposal.reasoning,
                        "blocked_by": ["Quote became stale during analysis"],
                    })
                    continue

                quote = current_quote
                quote_age = current_age
                executable_price = (
                    current_quote.ask if proposal.direction == TradeDirection.BUY else current_quote.bid
                )
                if spec.point > 0 and proposal.entry_price is not None:
                    proposal.slippage_points = round(
                        abs(executable_price - proposal.entry_price) / spec.point, 2
                    )

                peak_equity = max(stored_peak, float(account.equity))
                risk_result = self.risk.check_proposal(
                    proposal=proposal,
                    account=account,
                    positions=positions_before,
                    orders=orders_before,
                    spread_points=current_quote.spread_points,
                    daily_loss_usd=daily_loss,
                    news_blackout_active=(
                        proposal.setup_type == SetupType.SCALP
                        and proposal.fundamental_assessment is not None
                        and proposal.fundamental_assessment.news_risk == "high"
                    ),
                    spec=spec,
                    peak_equity=peak_equity,
                )

                decision = (
                    "ready_for_human_review"
                    if risk_result.passed and proposal.status != TradeStatus.REJECTED_RISK
                    else "blocked_by_risk"
                )
                blocked_by = list(risk_result.violations)
                if proposal.status == TradeStatus.REJECTED_RISK and proposal.rejection_reason:
                    if proposal.rejection_reason not in blocked_by:
                        blocked_by.append(proposal.rejection_reason)

                proposal_results.append({
                    "proposal_id": proposal.proposal_id,
                    "setup_type": proposal.setup_type.value,
                    "timeframe": proposal.timeframe,
                    "direction": proposal.direction.value,
                    "decision": decision,
                    "status": proposal.status.value,
                    "entry_price": proposal.entry_price,
                    "stop_loss": proposal.stop_loss,
                    "take_profit": proposal.take_profit,
                    "position_size_lots": proposal.position_size_lots,
                    "risk_amount_usd": proposal.risk_amount_usd,
                    "risk_reward_ratio": proposal.risk_reward_ratio,
                    "confidence": proposal.confidence,
                    "slippage_points": proposal.slippage_points,
                    "reasoning": proposal.reasoning,
                    "invalidation": proposal.invalidation,
                    "evidence": proposal.evidence,
                    "risk_check": _risk_payload(risk_result),
                    "blocked_by": blocked_by,
                })

            positions_after = await self.broker.get_positions()
            orders_after = await self.broker.get_orders(trade_symbol)
            position_signature_before = {
                (str(p.ticket), p.symbol, p.type, float(p.volume), float(p.price_open), p.sl, p.tp)
                for p in positions_before
            }
            position_signature_after = {
                (str(p.ticket), p.symbol, p.type, float(p.volume), float(p.price_open), p.sl, p.tp)
                for p in positions_after
            }
            order_signature_before = {
                (str(o.ticket), o.symbol, o.type, float(o.volume), float(o.price_open), o.sl, o.tp, o.state)
                for o in orders_before
            }
            order_signature_after = {
                (str(o.ticket), o.symbol, o.type, float(o.volume), float(o.price_open), o.sl, o.tp, o.state)
                for o in orders_after
            }
            order_state_unchanged = (
                position_signature_before == position_signature_after
                and order_signature_before == order_signature_after
            )

            ready_count = sum(1 for item in proposal_results if item["decision"] == "ready_for_human_review")
            blocked_count = sum(1 for item in proposal_results if item["decision"] in {"blocked", "blocked_by_risk"})
            signal_count = sum(
                1 for item in proposal_results
                if item.get("direction") in {TradeDirection.BUY.value, TradeDirection.SELL.value}
            )
            if global_issues:
                overall = "blocked"
            elif blocked_count:
                if ready_count:
                    overall = "partial"
                elif any(not item["passed"] for item in data_quality.values()):
                    overall = "insufficient_market_data"
                else:
                    overall = "blocked"
            elif ready_count:
                overall = "ready_for_human_review"
            elif any(not item["passed"] for item in data_quality.values()):
                overall = "insufficient_market_data"
            else:
                overall = "no_trade_signal"

            return {
                "schema_version": 1,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "status": overall,
                "symbol": trade_symbol,
                "mode": mode,
                "connection": {
                    "connected": True,
                    "broker_type": "mt5_demo",
                    "backend": getattr(self.broker, "_backend", None) or "mt5linux",
                    "server_utc_offset_hours": float(
                        getattr(self.broker, "server_utc_offset_hours", 0.0)
                    ),
                    "timestamp_basis": "UTC (MT5 server offset normalized)",
                    "demo_mode_verified": demo_verified,
                    "server": account.server,
                    "login_suffix": str(account.login)[-4:],
                },
                "account": _account_payload(account),
                "market": {
                    "symbol": quote.symbol,
                    "bid": quote.bid,
                    "ask": quote.ask,
                    "spread_price": quote.spread_price,
                    "spread_points": quote.spread_points,
                    "point": spec.point,
                    "digits": spec.digits,
                    "tick_size": spec.tick_size,
                    "tick_value": spec.tick_value,
                    "contract_size": spec.contract_size,
                    "min_lot": spec.min_lot,
                    "max_lot": spec.max_lot,
                    "lot_step": spec.lot_step,
                    "quote_time": _aware(quote.timestamp).isoformat(),
                    "quote_age_seconds": round(quote_age, 2),
                },
                "data_quality": data_quality,
                "safety_checks": {
                    "demo_account_verified": demo_verified,
                    "account_currency_usd": str(account.currency).upper() == "USD",
                    "account_trade_allowed": bool(account.trade_allowed),
                    "instrument_trade_allowed": bool(spec.trade_allowed),
                    "quote_fresh_and_valid": not quote_issues,
                    "human_approval_required": bool(self.settings.require_human_approval),
                    "global_issues": global_issues,
                },
                "risk_context": {
                    "daily_realized_loss_usd": daily_loss,
                    "stored_peak_equity_usd": stored_peak,
                    "open_positions": len(positions_before),
                    "pending_orders": len(orders_before),
                    "max_risk_per_trade_pct": self.settings.max_risk_per_trade_pct,
                    "max_daily_loss_pct": self.settings.max_daily_loss_pct,
                    "max_drawdown_pct": self.settings.max_drawdown_pct,
                    "max_spread_points": self.settings.max_spread_points,
                    "max_scalp_spread_points": self.settings.max_scalp_spread_points,
                    "max_slippage_points": self.settings.max_slippage_points,
                },
                "proposals": proposal_results,
                "summary": {
                    "strategies_evaluated": len(targets),
                    "signals_generated": signal_count,
                    "ready_for_human_review": ready_count,
                    "blocked": blocked_count,
                    "no_trade": sum(1 for item in proposal_results if item["decision"] == "no_trade"),
                },
                "execution": {
                    "mode": "read_only",
                    "order_submission_attempted": False,
                    "orders_submitted": 0,
                    "position_management_attempted": False,
                    "approval_required_before_execution": bool(self.settings.require_human_approval),
                    "broker_order_methods_called": [],
                    "position_state_unchanged_by_this_run": order_state_unchanged,
                    "journal_proposal_writes": False,
                    "journal_trade_writes": False,
                },
            }
        finally:
            if not was_connected and await self.broker.is_connected():
                await self.broker.disconnect()
