"""Stage 6: Trade execution engine.

Handles durable proposal approvals, non-overrideable risk validation, broker
order execution, broker-side deal reconciliation, breakeven / trailing stop
management, scalp max-hold exits, and manual closures.
"""

from __future__ import annotations

import logging
import math
import os
import uuid
from datetime import datetime, timedelta, timezone

from ..config import get_settings
from .broker import (
    Broker,
    BrokerError,
    BrokerOrderNotExecuted,
    MT5Broker,
    adverse_slippage_points,
)
from .journal import TradeJournal
from .risk import RiskEngine
from .strategy_performance import extract_strategy_ids
from .types import (
    BrokerAccount,
    SetupType,
    TradeDirection,
    TradeProposal,
    TradeRecord,
    TradeStatus,
)

log = logging.getLogger(__name__)


def _aware(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


class ExecutionEngine:
    """Executes risk-approved trade proposals through the connected broker."""

    def __init__(
        self,
        broker: Broker | None = None,
        journal: TradeJournal | None = None,
        settings=None,
    ):
        self.settings = settings or get_settings()
        self.broker = broker
        self.journal = journal or TradeJournal()
        self.risk = RiskEngine(self.settings)
        self._pending_approvals: dict[str, TradeProposal] = {}
        self._auto_mode = bool(self.journal.get_state("auto_mode", False))

    def _news_block_reason(self, proposal: TradeProposal, explicit_active: bool = False) -> str | None:
        if self.settings.broker_type != "mt5_demo":
            return None
        from .news_guard import news_blackout_reason
        return news_blackout_reason(
            proposal=proposal,
            journal=self.journal,
            settings=self.settings,
            explicitly_active=explicit_active,
        )

    def _is_kill_switch_active(self) -> bool:
        return bool(
            self.settings.emergency_shutdown
            or self.journal.get_state("emergency_shutdown", False)
        )

    async def _demo_write_block_reason(self) -> str | None:
        """Return a fail-closed reason before any non-mock broker mutation."""
        if self.settings.broker_type == "mock":
            return None
        if self.settings.broker_type != "mt5_demo":
            return "Only MT5 demo execution is permitted; live broker execution is disabled."
        if self.settings.allow_live_trading:
            return "ALLOW_LIVE_TRADING must be false."
        enabled = os.getenv("BULLIONYX_ENABLE_DEMO_TRADING", "false").strip().lower()
        if enabled not in {"1", "true", "yes", "on"}:
            return "BULLIONYX_ENABLE_DEMO_TRADING is disabled."
        expected_server = str(self.settings.mt5_server or "").strip()
        if not expected_server:
            return "MT5_SERVER must identify the intended MT5 demo server."
        if not isinstance(self.broker, MT5Broker) or not bool(getattr(self.broker, "demo_only", False)):
            return "Active broker is not an MT5 demo-only broker."
        try:
            if not await self.broker.is_connected():
                await self.broker.connect()
            if not await self.broker.is_connected():
                return "MT5 terminal heartbeat failed."
            account = await self.broker.get_account()
        except Exception as exc:
            return f"MT5 demo account verification failed: {type(exc).__name__}: {exc}"
        actual_server = str(account.server or "").strip()
        if actual_server.casefold() != expected_server.casefold():
            return (
                f"MT5 account server mismatch: expected {expected_server!r}, "
                f"received {actual_server!r}."
            )
        if not account.trade_allowed:
            return "MT5 account trading permission is disabled."
        try:
            terminal = await self.broker.get_terminal_status()
        except Exception as exc:
            return f"MT5 terminal permission check failed: {type(exc).__name__}: {exc}"
        if not terminal.get("connected", False):
            return "MT5 terminal reports that it is disconnected."
        if not terminal.get("trade_allowed", False):
            return "MT5 terminal Algo Trading permission is disabled."
        if terminal.get("tradeapi_disabled", True):
            return "MT5 terminal reports automated trading API disabled."
        return None

    def _mt5_sync_block_reason(self) -> str | None:
        """Require a recent MT5 sync; historical journal gaps do not freeze execution.

        Every proposal still receives a fresh broker positions/orders snapshot and
        the full risk, exposure, quote, spread, news, and demo-only checks below.
        Unmatched CLOSED journal rows affect historical reporting, not present
        broker exposure, so their presence alone must not block new entries.
        """
        if self.settings.broker_type != "mt5_demo" or not isinstance(self.broker, MT5Broker):
            return None
        state = self.journal.get_state("mt5_sync_status", {}) or {}
        if not isinstance(state, dict) or not state.get("last_success_at"):
            return "MT5 history sync has not completed successfully; new entries are blocked."
        # Deliberately do not block on state.status == "degraded" or
        # positions_missing_history. These describe unresolved historical rows;
        # the fresh broker snapshot and risk engine below govern current exposure.
        try:
            last_success = datetime.fromisoformat(
                str(state["last_success_at"]).replace("Z", "+00:00")
            )
            last_success = _aware(last_success)
        except Exception:
            return "MT5 history sync timestamp is invalid; new entries are blocked."
        maximum_age = max(
            45.0,
            float(getattr(self.settings, "mt5_sync_interval_seconds", 15.0)) * 3.0,
        )
        age = (datetime.now(timezone.utc) - last_success).total_seconds()
        if age < -5.0 or age > maximum_age:
            return (
                f"MT5 history sync is stale ({age:.1f}s old; maximum {maximum_age:.1f}s); "
                "new entries are blocked."
            )
        return None

    async def _reject_execution(
        self,
        proposal: TradeProposal,
        reason: str,
        status: TradeStatus = TradeStatus.REJECTED_RISK,
        extra_meta: dict | None = None,
    ) -> TradeRecord:
        proposal.status = status
        proposal.rejection_reason = reason
        self.journal.save_proposal(proposal)
        record = self._make_record(
            proposal,
            status=status,
            rejection_reason=reason,
            extra_meta=extra_meta,
        )
        await self.journal.write(record)
        log.warning("Execution blocked for proposal %s: %s", proposal.proposal_id, reason)
        return record

    # ------------------------------------------------------------------
    # Proposal approval workflow (persisted in journal)
    # ------------------------------------------------------------------
    def submit_for_approval(self, proposal: TradeProposal) -> str:
        if self._is_kill_switch_active():
            proposal.status = TradeStatus.REJECTED_RISK
            proposal.rejection_reason = "Emergency shutdown is active -- proposal blocked"
            log.warning("Proposal %s blocked by emergency shutdown", proposal.proposal_id)
            self._pending_approvals[proposal.proposal_id] = proposal
            self.journal.save_proposal(proposal)
            return proposal.proposal_id

        if (
            not self.settings.require_human_approval
            and self.is_auto_mode()
            and self.settings.broker_type == "mock"
        ):
            proposal.status = TradeStatus.APPROVED
            proposal.approved_by = "system_auto"
            proposal.approved_at = datetime.now(timezone.utc)
            log.info("Auto-approved proposal %s (autonomous mode)", proposal.proposal_id)
        else:
            proposal.status = TradeStatus.PENDING_APPROVAL
            log.info(
                "Proposal %s queued for human approval: %s %s @ %s",
                proposal.proposal_id, proposal.direction.value, proposal.symbol, proposal.entry_price,
            )
        self._pending_approvals[proposal.proposal_id] = proposal
        self.journal.save_proposal(proposal)
        return proposal.proposal_id

    def get_proposal(self, proposal_id: str) -> TradeProposal | None:
        prop = self._pending_approvals.get(proposal_id)
        if prop is not None:
            return prop
        prop = self.journal.get_proposal(proposal_id)
        if prop is not None:
            self._pending_approvals[proposal_id] = prop
        return prop

    def approve_proposal(self, proposal_id: str, approved_by: str = "human") -> TradeProposal | None:
        proposal = self.get_proposal(proposal_id)
        if not proposal:
            log.warning("Proposal %s not found", proposal_id)
            return None
        if proposal.status != TradeStatus.PENDING_APPROVAL:
            log.warning("Proposal %s is not pending (status=%s)", proposal_id, proposal.status.value)
            return proposal
        proposal.status = TradeStatus.APPROVED
        proposal.approved_by = approved_by
        proposal.approved_at = datetime.now(timezone.utc)
        self._pending_approvals[proposal_id] = proposal
        self.journal.save_proposal(proposal)
        log.info("Proposal %s approved by %s", proposal_id, approved_by)
        return proposal

    def reject_proposal(self, proposal_id: str, reason: str, rejected_by: str = "human") -> TradeProposal | None:
        proposal = self.get_proposal(proposal_id)
        if not proposal:
            return None
        proposal.status = TradeStatus.REJECTED_HUMAN
        proposal.rejection_reason = f"{reason} (by {rejected_by})"
        self._pending_approvals[proposal_id] = proposal
        self.journal.save_proposal(proposal)
        log.info("Proposal %s rejected by %s: %s", proposal_id, rejected_by, reason)
        return proposal

    def list_pending(self) -> list[TradeProposal]:
        persisted = self.journal.list_proposals(status=TradeStatus.PENDING_APPROVAL.value)
        seen = {p.proposal_id for p in persisted}
        for pid, prop in self._pending_approvals.items():
            if prop.status == TradeStatus.PENDING_APPROVAL and pid not in seen:
                persisted.append(prop)
        return persisted

    # ------------------------------------------------------------------
    # Risk-checked execution
    # ------------------------------------------------------------------
    async def execute_proposal(
        self,
        proposal: TradeProposal,
        account: BrokerAccount | None = None,
        spread_points: float | None = None,
        daily_loss_usd: float | None = None,
        news_blackout_active: bool = False,
    ) -> TradeRecord:
        trade_symbol = str(proposal.symbol or "").strip().upper().replace("/", "")
        if trade_symbol != "XAUUSD":
            return await self._reject_execution(
                proposal,
                f"BULLIONYX is XAUUSD-only; refusing to execute {proposal.symbol!r}.",
            )

        if self._is_kill_switch_active():
            proposal.status = TradeStatus.REJECTED_RISK
            proposal.rejection_reason = "Emergency shutdown is active -- all trading blocked"
            self.journal.save_proposal(proposal)
            record = self._make_record(
                proposal,
                status=TradeStatus.REJECTED_RISK,
                rejection_reason=proposal.rejection_reason,
            )
            await self.journal.write(record)
            log.warning("Execution blocked for proposal %s: emergency shutdown active", proposal.proposal_id)
            return record

        if proposal.status != TradeStatus.APPROVED:
            record = self._make_record(
                proposal,
                status=TradeStatus.REJECTED_HUMAN if proposal.status == TradeStatus.PENDING_APPROVAL else proposal.status,
                rejection_reason="Proposal not approved for execution",
            )
            await self.journal.write(record)
            return record

        if self.settings.broker_type != "mock":
            approver = str(proposal.approved_by or "").strip().lower()
            if approver.startswith("autonomous_"):
                autonomy_record = self.journal.get_state(
                    f"autonomous_execution_authorized:{proposal.proposal_id}", False
                )
                autonomy_enabled = os.getenv(
                    "BULLIONYX_ENABLE_AUTONOMOUS_DEMO", "false"
                ).strip().lower() in {"1", "true", "yes", "on"}
                if (
                    self.settings.broker_type != "mt5_demo"
                    or not autonomy_enabled
                    or not autonomy_record
                ):
                    return await self._reject_execution(
                        proposal,
                        "Autonomous execution requires an explicitly enabled MT5 demo runner authorization.",
                        status=TradeStatus.REJECTED_HUMAN,
                    )
            elif not approver or approver == "system_auto":
                return await self._reject_execution(
                    proposal,
                    "Explicit human approval is required outside the authorized autonomous demo runner.",
                    status=TradeStatus.REJECTED_HUMAN,
                )
            safety_reason = await self._demo_write_block_reason()
            if safety_reason:
                return await self._reject_execution(proposal, safety_reason)
            sync_reason = self._mt5_sync_block_reason()
            if sync_reason:
                return await self._reject_execution(proposal, sync_reason)

        # Final gate inside the execution engine: dashboard, runner, CLI and
        # MCP callers cannot bypass this timestamped news assessment/calendar.
        news_reason = self._news_block_reason(proposal, explicit_active=news_blackout_active)
        if news_reason:
            return await self._reject_execution(proposal, news_reason)

        if not self.broker:
            record = self._make_record(proposal, status=TradeStatus.FAILED, rejection_reason="No broker connected")
            await self.journal.write(record)
            return record

        already_connected = await self.broker.is_connected()
        if not already_connected:
            await self.broker.connect()

        try:
            live_account = account or await self.broker.get_account()
            spec = await self.broker.get_instrument_spec(proposal.symbol)
            live_price = await self.broker.get_price(proposal.symbol)
            if live_price.is_stale(self.settings.max_tick_age_seconds):
                proposal.status = TradeStatus.REJECTED_RISK
                proposal.rejection_reason = f"Stale broker quote (> {self.settings.max_tick_age_seconds:.0f}s)"
                self.journal.save_proposal(proposal)
                record = self._make_record(proposal, status=TradeStatus.REJECTED_RISK, rejection_reason=proposal.rejection_reason)
                await self.journal.write(record)
                return record

            eff_spread = spread_points if spread_points is not None else live_price.spread_points
            all_positions = await self.broker.get_positions()
            pending_orders = await self.broker.get_orders(proposal.symbol)
            eff_daily_loss = daily_loss_usd if daily_loss_usd is not None else await self.journal.get_daily_loss_usd()
            day_key = datetime.now(timezone.utc).date().isoformat()
            baseline_key = self.journal.account_state_key(
                f"ai_daily_start_equity:{day_key}", live_account
            )
            baseline_raw = self.journal.get_state(baseline_key, None)
            try:
                daily_loss_reference_equity = float(baseline_raw or 0.0)
            except (TypeError, ValueError):
                daily_loss_reference_equity = 0.0
            if daily_loss_reference_equity <= 0:
                daily_loss_reference_equity = float(live_account.equity)
            if (
                self.settings.broker_type == "mt5_demo"
                and getattr(self.settings, "autonomous_strategy_radar_execution", False)
            ):
                # The continuous demo profile uses current balance-based sizing
                # and has no historical peak-equity order blocker.
                peak_eq = None
            else:
                peak_eq = self.journal.update_peak_equity(live_account.equity, account=live_account)

            # Measure the proposal against the latest executable side of the quote.
            live_exec_price = live_price.ask if proposal.direction == TradeDirection.BUY else live_price.bid
            if proposal.entry_price is not None and spec.point > 0:
                proposal.slippage_points = adverse_slippage_points(
                    proposal.direction,
                    float(proposal.entry_price),
                    live_exec_price,
                    float(spec.point),
                )
                if proposal.slippage_points > float(self.settings.max_slippage_points):
                    details = {
                        "expected_price": float(proposal.entry_price),
                        "live_bid": float(live_price.bid),
                        "live_ask": float(live_price.ask),
                        "tick_time": live_price.timestamp.isoformat(),
                        "spread_price": float(live_price.spread_price),
                        "spread_points": float(live_price.spread_points),
                        "slippage_points": float(proposal.slippage_points),
                    }
                    reason = (
                        f"Slippage {proposal.slippage_points:.1f} points exceeds maximum "
                        f"{float(self.settings.max_slippage_points):.1f}; no order was sent."
                    )
                    log.warning(
                        "XAUUSD entry rejected for adverse slippage: expected_price=%.5f "
                        "live_bid=%.5f live_ask=%.5f tick_time=%s spread_price=%.5f "
                        "spread_points=%.1f slippage_points=%.1f maximum=%.1f",
                        proposal.entry_price, live_price.bid, live_price.ask,
                        live_price.timestamp.isoformat(), live_price.spread_price,
                        live_price.spread_points, proposal.slippage_points,
                        float(self.settings.max_slippage_points),
                    )
                    return await self._reject_execution(
                        proposal, reason, extra_meta=details
                    )

            # Deterministic, non-overrideable risk check
            risk_result = self.risk.check_proposal(
                proposal=proposal,
                account=live_account,
                positions=all_positions,
                orders=pending_orders,
                spread_points=eff_spread,
                daily_loss_usd=eff_daily_loss,
                daily_loss_reference_equity=daily_loss_reference_equity,
                news_blackout_active=news_blackout_active,
                existing_proposal_for_symbol=False,
                spec=spec,
                peak_equity=peak_eq,
            )

            if not risk_result.passed:
                proposal.status = TradeStatus.REJECTED_RISK
                proposal.rejection_reason = "; ".join(risk_result.violations)
                self.journal.save_proposal(proposal)
                record = self._make_record(
                    proposal,
                    status=TradeStatus.REJECTED_RISK,
                    rejection_reason=proposal.rejection_reason,
                    extra_meta={"risk_violations": risk_result.violations, "spread_points": eff_spread},
                )
                await self.journal.write(record)
                log.warning("Proposal %s rejected by risk engine: %s", proposal.proposal_id, proposal.rejection_reason)
                return record

            # Atomically reserve this unique proposal. Positive configured
            # count limits are enforced here; a zero limit means unlimited
            # concurrent XAUUSD reservations without duplicate submissions.
            if not self.journal.claim_execution(
                proposal.proposal_id,
                trade_symbol,
                max_simultaneous_positions=int(self.settings.max_simultaneous_positions),
                max_positions_per_symbol=int(
                    getattr(self.settings, "max_positions_per_symbol", 1)
                ),
            ):
                return await self._reject_execution(
                    proposal,
                    "This proposal already has an execution reservation, or a configured "
                    "positive concurrent-position limit has been reached.",
                    status=TradeStatus.CANCELLED,
                )

            # Adjust lot size & recompute risk if trimmed by 1 lot step
            if 0 < risk_result.adjusted_position_size_lots < proposal.position_size_lots:
                proposal.position_size_lots = risk_result.adjusted_position_size_lots
                proposal.risk_amount_usd = risk_result.risk_amount_usd

            # Re-anchor SL/TP safely to exact fill reference if quote moved slightly within slippage tolerance
            stop_loss = proposal.stop_loss
            take_profit = proposal.take_profit
            if proposal.entry_price is not None and stop_loss is not None:
                sl_dist = abs(proposal.entry_price - stop_loss)
                tp_dist = abs((take_profit or proposal.entry_price) - proposal.entry_price)
                if proposal.direction == TradeDirection.BUY:
                    stop_loss = round(live_exec_price - sl_dist, spec.digits)
                    if take_profit is not None:
                        take_profit = round(live_exec_price + tp_dist, spec.digits)
                else:
                    stop_loss = round(live_exec_price + sl_dist, spec.digits)
                    if take_profit is not None:
                        take_profit = round(live_exec_price - tp_dist, spec.digits)

            tag = "SC" if proposal.setup_type == SetupType.SCALP else "ST"
            order = await self.broker.place_order(
                symbol=proposal.symbol,
                direction=proposal.direction,
                volume=proposal.position_size_lots,
                stop_loss=stop_loss,
                take_profit=take_profit,
                comment=f"BYX-{tag}-{proposal.proposal_id[-6:]}",
                magic=202602 if proposal.setup_type == SetupType.SCALP else 202601,
                expected_price=proposal.entry_price,
            )

            now = datetime.now(timezone.utc)
            requested_volume = float(proposal.position_size_lots)
            filled_volume = float(order.volume)
            if not math.isfinite(filled_volume) or filled_volume <= 0:
                raise BrokerError(
                    "Broker returned an order without a trustworthy executed volume; "
                    "execution claim remains locked pending history reconciliation."
                )
            if filled_volume > requested_volume + max(spec.lot_step, 1e-8):
                raise BrokerError(
                    f"Broker fill {filled_volume} exceeds requested {requested_volume}; "
                    "execution claim remains locked pending reconciliation."
                )
            is_partial_fill = str(order.state).lower() in {"partial", "partially_filled"} or (
                filled_volume < requested_volume - max(spec.lot_step * 0.5, 1e-8)
            )
            proposal.position_size_lots = filled_volume
            if requested_volume > 0:
                proposal.risk_amount_usd = round(
                    float(proposal.risk_amount_usd or 0.0) * filled_volume / requested_volume, 2
                )
            proposal.status = TradeStatus.PARTIALLY_FILLED if is_partial_fill else TradeStatus.FILLED
            self.journal.save_proposal(proposal)

            position_ticket = order.position_ticket or order.ticket
            record = self._make_record(
                proposal,
                status=TradeStatus.OPEN,
                entry_price=order.price_open,
                stop_loss=order.sl if order.sl is not None else stop_loss,
                take_profit=order.tp if order.tp is not None else take_profit,
                broker_order_id=str(order.ticket),
                broker_position_ticket=str(position_ticket),
                open_order_id=str(order.ticket),
                submitted_at=now,
                filled_at=now,
                extra_meta={
                    "spread_points": eff_spread,
                    "slippage_points": proposal.slippage_points,
                    "initial_stop_loss": order.sl if order.sl is not None else stop_loss,
                    "initial_risk_distance": round(abs(order.price_open - (order.sl or stop_loss or order.price_open)), max(4, spec.digits)),
                    "contract_size": spec.contract_size,
                    "usd_per_unit": (spec.tick_value / spec.tick_size) if (spec.tick_value > 0 and spec.tick_size > 0) else spec.contract_size,
                    "point": spec.point,
                    "digits": spec.digits,
                    "requested_volume_lots": requested_volume,
                    "filled_volume_lots": filled_volume,
                    "unfilled_volume_lots": max(0.0, requested_volume - filled_volume),
                    "partial_fill": is_partial_fill,
                    "broker_order": {
                        "ticket": order.ticket,
                        "position_ticket": position_ticket,
                        "symbol": order.symbol,
                        "type": order.type,
                        "volume": order.volume,
                        "price_open": order.price_open,
                        "state": order.state,
                        "comment": order.comment,
                    },
                },
            )
            await self.journal.write(record)
            self.journal.finish_execution_claim(
                proposal.proposal_id,
                "partially_filled" if is_partial_fill else "filled",
                {
                    "trade_id": record.trade_id,
                    "order_ticket": order.ticket,
                    "position_ticket": position_ticket,
                    "requested_volume": requested_volume,
                    "filled_volume": filled_volume,
                    "state": order.state,
                },
            )
            log.info(
                "Order executed [%s/%s]: ticket=%s %s %.2f/%.2f lots @ %.2f SL=%s TP=%s state=%s",
                proposal.setup_type.value, proposal.timeframe,
                order.ticket, proposal.direction.value, filled_volume, requested_volume,
                order.price_open, record.stop_loss, record.take_profit, order.state,
            )
            return record
        except BrokerOrderNotExecuted as exc:
            # The MT5 adapter has positively established that order_send was
            # not executed (or MT5 returned a definitive rejection). This is
            # retryable after fresh market/account validation, not an uncertain fill.
            reason = str(exc)
            log.warning(
                "MT5 confirmed no execution for proposal %s: %s",
                proposal.proposal_id,
                reason,
            )
            proposal.status = TradeStatus.REJECTED_RISK
            proposal.rejection_reason = reason
            self.journal.save_proposal(proposal)
            record = self._make_record(
                proposal,
                status=TradeStatus.REJECTED_RISK,
                rejection_reason=reason,
                extra_meta={
                    "execution_outcome_uncertain": False,
                    "broker_order_sent": False,
                    "retry_requires_fresh_quote_and_risk_recheck": True,
                },
            )
            await self.journal.write(record)
            self.journal.finish_execution_claim(
                proposal.proposal_id,
                "rejected_before_execution",
                {"error": reason, "broker_order_sent": False},
            )
            self.journal.release_execution_symbol(proposal.proposal_id)
            return record
        except Exception as exc:
            log.exception("Order execution failed for proposal %s", proposal.proposal_id)
            proposal.status = TradeStatus.FAILED
            proposal.rejection_reason = str(exc)
            self.journal.save_proposal(proposal)
            record = self._make_record(proposal, status=TradeStatus.FAILED, rejection_reason=str(exc))
            record.metadata["execution_outcome_uncertain"] = True
            await self.journal.write(record)
            self.journal.finish_execution_claim(
                proposal.proposal_id,
                "failed_or_uncertain",
                {"error": f"{type(exc).__name__}: {exc}", "manual_reconciliation_required": True},
            )
            return record
        finally:
            if not already_connected:
                await self.broker.disconnect()

    def _make_record(
        self,
        proposal: TradeProposal,
        *,
        status: TradeStatus,
        entry_price: float | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        broker_order_id: str | None = None,
        broker_position_ticket: str | None = None,
        open_order_id: str | None = None,
        submitted_at: datetime | None = None,
        filled_at: datetime | None = None,
        rejection_reason: str | None = None,
        extra_meta: dict | None = None,
    ) -> TradeRecord:
        meta = {
            "setup_type": proposal.setup_type.value,
            "timeframe": proposal.timeframe,
            "invalidation": proposal.invalidation,
            "reasoning": str(proposal.reasoning or "")[:2000],
            "evidence": list(proposal.evidence or [])[:20],
            "confidence": proposal.confidence,
            "atr": proposal.technical_signal.atr if proposal.technical_signal else 0.0,
            "market_condition": proposal.market_conditions.condition.value if proposal.market_conditions else "unknown",
            # These are candidate IDs present in the analyst's evidence, not a claim
            # that every listed strategy independently caused the resulting trade.
            "strategy_context_ids": extract_strategy_ids(proposal.evidence or []),
            "strategy_attribution_model": "strategy_context_co_occurrence",
            "strategy_radar_managed": bool(
                proposal.technical_signal
                and str(proposal.technical_signal.source).casefold() == "strategy_brain"
            ),
            "strategy_id": next((
                str(item).split("=", 1)[1]
                for item in (proposal.evidence or [])
                if str(item).startswith("strategy_id=")
            ), None),
        }
        if extra_meta:
            meta.update(extra_meta)
        return TradeRecord(
            trade_id=f"tr-{uuid.uuid4().hex[:12]}",
            proposal_id=proposal.proposal_id,
            signal_id=proposal.technical_signal.signal_id if proposal.technical_signal else None,
            symbol=proposal.symbol,
            direction=proposal.direction,
            entry_price=entry_price if entry_price is not None else proposal.entry_price,
            stop_loss=stop_loss if stop_loss is not None else proposal.stop_loss,
            take_profit=take_profit if take_profit is not None else proposal.take_profit,
            position_size_lots=proposal.position_size_lots,
            risk_amount_usd=proposal.risk_amount_usd,
            status=status,
            broker_order_id=broker_order_id,
            broker_position_ticket=broker_position_ticket,
            open_order_id=open_order_id,
            rejection_reason=rejection_reason,
            created_at=datetime.now(timezone.utc),
            submitted_at=submitted_at,
            filled_at=filled_at,
            metadata=meta,
        )

    # ------------------------------------------------------------------
    # Active position monitoring, reconciliation, BE, trailing, max-hold
    # ------------------------------------------------------------------
    async def monitor_positions(self) -> list[TradeRecord]:
        if not self.broker:
            return []
        safety_reason = await self._demo_write_block_reason()
        if safety_reason:
            log.warning("Position management blocked: %s", safety_reason)
            return []
        already_connected = await self.broker.is_connected()
        if not already_connected:
            await self.broker.connect()
        try:
            positions = await self.broker.get_positions()
            open_trades = await self.journal.get_open_trades()
            now = datetime.now(timezone.utc)
            updated_or_closed: list[TradeRecord] = []
            radar_managed = any(
                self._is_strategy_radar_managed(record)
                for record in open_trades
            )
            market_quote = None
            if radar_managed:
                try:
                    # Profit-capture decisions use a validated, fresh broker quote;
                    # never make an exit decision from an old cached position price.
                    market_quote = await self.broker.get_price("XAUUSD")
                except BrokerError as exc:
                    log.warning("Near-target profit capture paused until XAUUSD quote recovers: %s", exc)

            broker_map = {str(p.ticket): p for p in positions}

            # Manage active open positions
            for pos in positions:
                record = await self.journal.find_by_position(str(pos.ticket))
                if not record:
                    continue
                record.metadata = record.metadata or {}
                record.metadata["unrealized_pnl_usd"] = round(pos.profit, 2)
                record.metadata["price_current"] = pos.price_current
                record.metadata["swap"] = pos.swap

                radar_managed_position = self._is_strategy_radar_managed(record)
                if radar_managed_position and market_quote is None:
                    # The position snapshot's price_current may itself be stale.
                    # Do not trail, recalculate targets, capture reversals, or
                    # apply a time exit without a separately validated live quote.
                    # The broker-side SL/TP remains active until the feed recovers.
                    await self.journal.update(record)
                    continue

                if market_quote is not None and radar_managed_position:
                    # Bring older radar trades onto the same timeframe target
                    # horizon used for new proposals. This shortens legacy 3R
                    # targets where appropriate without widening any nearer TP.
                    target_update = await self._apply_strategy_target_horizon(
                        pos, record, market_quote
                    )
                    if target_update:
                        updated_or_closed.append(target_update)
                        if target_update.status == TradeStatus.CLOSED:
                            continue

                    if bool(getattr(self.settings, "autonomous_demo_take_profit_capture_enabled", True)):
                        capture_reason = self._target_approach_reversal_reason(
                            pos, record, market_quote
                        )
                        if capture_reason:
                            try:
                                closed = await self.close_position(record.trade_id, reason=capture_reason)
                                if closed:
                                    updated_or_closed.append(closed)
                                    continue
                            except Exception as exc:
                                log.warning(
                                    "Near-target profit capture failed for XAUUSD ticket=%s: %s",
                                    pos.ticket, exc,
                                )

                if market_quote is not None and self._is_strategy_radar_managed(record):
                    time_exit_reason = self._strategy_time_horizon_reason(record, now)
                    if time_exit_reason:
                        try:
                            closed = await self.close_position(
                                record.trade_id, reason=time_exit_reason
                            )
                            if closed:
                                updated_or_closed.append(closed)
                                continue
                        except Exception as exc:
                            log.warning(
                                "Strategy time-horizon close failed for XAUUSD ticket=%s: %s",
                                pos.ticket, exc,
                            )

                # Max hold time exit for SCALP positions
                setup_type = str(record.metadata.get("setup_type") or "setup")
                opened_at = _aware(record.filled_at or record.created_at)
                age_minutes = (now - opened_at).total_seconds() / 60.0
                if setup_type == SetupType.SCALP.value and age_minutes >= self.settings.scalp_max_hold_minutes:
                    try:
                        closed = await self.close_position(record.trade_id, reason="scalp_max_hold_timeout")
                        if closed:
                            updated_or_closed.append(closed)
                    except Exception as exc:
                        log.warning("Failed scalp max-hold close for %s: %s", record.trade_id, exc)
                    continue

                # Breakeven & ATR trailing stop protection
                prior_sl = record.stop_loss
                await self._manage_trailing_stop(pos, record)
                await self.journal.update(record)
                if (
                    record.stop_loss != prior_sl
                    and all(item.trade_id != record.trade_id for item in updated_or_closed)
                ):
                    updated_or_closed.append(record)

            # Missing local rows are not closed by assumption. The MT5 history
            # synchronizer owns closure reconciliation and requires actual OUT,
            # INOUT or OUT_BY deal evidence before recording a broker P&L.
            still_missing = [
                record for record in open_trades
                if record.broker_position_ticket
                and str(record.broker_position_ticket) not in broker_map
            ]
            for record in still_missing:
                log.debug(
                    "Position %s is absent from the live MT5 snapshot; waiting for "
                    "history-deal reconciliation before changing journal status.",
                    record.broker_position_ticket,
                )

            return updated_or_closed
        finally:
            if not already_connected:
                await self.broker.disconnect()

    def _strategy_time_horizon_reason(
        self, record: TradeRecord, now: datetime
    ) -> str | None:
        """Exit a strategy-radar position that has exceeded its timeframe horizon."""
        if not self._is_strategy_radar_managed(record):
            return None
        meta = record.metadata or {}
        timeframe = str(meta.get("timeframe") or "H1").upper()
        defaults = {"M5": 90.0, "M15": 240.0, "H1": 720.0, "H4": 2160.0}
        setting_name = f"autonomous_demo_max_hold_minutes_{timeframe.lower()}"
        try:
            max_hold_minutes = float(getattr(
                self.settings, setting_name, defaults.get(timeframe, 720.0)
            ))
        except (TypeError, ValueError):
            max_hold_minutes = defaults.get(timeframe, 720.0)
        if not math.isfinite(max_hold_minutes) or max_hold_minutes <= 0:
            return None
        opened_at = _aware(record.filled_at or record.created_at)
        age_minutes = max(0.0, (now - opened_at).total_seconds() / 60.0)
        if age_minutes < max_hold_minutes:
            return None
        return (
            f"strategy_time_horizon_exit_{timeframe.lower()}_"
            f"{int(max_hold_minutes)}m"
        )

    async def _apply_strategy_target_horizon(self, pos, record: TradeRecord, quote) -> TradeRecord | None:
        """Tighten an older strategy-radar TP to the current timeframe horizon.

        This only moves a TP closer. If the recalculated target is already
        traded through, the position is closed at the current broker quote
        rather than waiting for a target now behind price.
        """
        meta = record.metadata or {}
        timeframe = str(meta.get("timeframe") or "H1").upper()
        defaults = {"M5": 1.50, "M15": 1.75, "H1": 2.00, "H4": 2.50}
        try:
            target_cap = float(getattr(
                self.settings,
                f"autonomous_demo_target_rr_{timeframe.lower()}",
                defaults.get(timeframe, 2.00),
            ))
        except (TypeError, ValueError):
            target_cap = defaults.get(timeframe, 2.00)
        if not math.isfinite(target_cap) or target_cap <= 0:
            return None

        entry = float(record.entry_price or pos.price_open or 0.0)
        stop = float(meta.get("initial_stop_loss") or record.stop_loss or pos.sl or 0.0)
        risk = float(meta.get("initial_risk_distance") or abs(entry - stop))
        # The live broker-side TP is authoritative; never widen a manual
        # tightening merely because the journal contains an older, farther TP.
        old_target = float(pos.tp or record.take_profit or 0.0)
        if not all(math.isfinite(value) and value > 0 for value in (entry, risk, old_target)):
            return None
        direction = str(getattr(record.direction, "value", record.direction)).casefold()
        if direction == "buy":
            if old_target <= entry:
                return None
        elif direction == "sell":
            if old_target >= entry:
                return None
        else:
            return None

        current_rr = abs(old_target - entry) / risk
        if current_rr <= target_cap + 1e-6:
            return None

        digits = max(0, int(meta.get("digits") or 2))
        new_target = round(
            entry + risk * target_cap if direction == "buy"
            else entry - risk * target_cap,
            digits,
        )
        current_exit_quote = float(quote.bid if direction == "buy" else quote.ask)
        crossed = (
            current_exit_quote >= new_target
            if direction == "buy"
            else current_exit_quote <= new_target
        )
        if crossed:
            try:
                closed = await self.close_position(
                    record.trade_id,
                    reason="timeframe_target_already_reached_after_target_recalibration",
                )
                return closed
            except Exception as exc:
                log.warning(
                    "Could not capture already-reached recalibrated TP for ticket=%s: %s",
                    pos.ticket, exc,
                )
                return None

        try:
            updated = await self.broker.modify_position(
                pos.ticket,
                stop_loss=pos.sl,
                take_profit=new_target,
            )
        except BrokerError as exc:
            log.warning(
                "Could not tighten legacy radar TP for ticket=%s from %.2f to %.2f: %s",
                pos.ticket, old_target, new_target, exc,
            )
            return None

        record.take_profit = float(updated.tp if getattr(updated, "tp", None) is not None else new_target)
        pos.tp = record.take_profit
        meta.update({
            "previous_take_profit_before_horizon_cap": old_target,
            "target_horizon_cap_r": target_cap,
            "target_horizon_adjusted_at": datetime.now(timezone.utc).isoformat(),
            "target_horizon_adjusted": True,
        })
        await self.journal.update(record)
        log.info(
            "Adjusted legacy XAUUSD radar TP: ticket=%s timeframe=%s %.2fR -> %.2fR (%.2f -> %.2f)",
            pos.ticket, timeframe, current_rr, target_cap, old_target, record.take_profit,
        )
        return record

    @staticmethod
    def _is_strategy_radar_managed(record: TradeRecord) -> bool:
        """Recognise current and pre-marker deterministic-radar journal rows."""
        meta = record.metadata or {}
        if bool(meta.get("strategy_radar_managed")):
            return True
        # Older rows persisted the proposal reasoning but predate the explicit
        # marker. Recover only entries whose own rationale names this engine;
        # generic strategy-context co-occurrence is not enough.
        reasoning = str(meta.get("reasoning") or "").casefold()
        return "deterministic strategy brain" in reasoning

    def _target_approach_reversal_reason(self, pos, record: TradeRecord, quote) -> str | None:
        """Lock a strategy trade when it nearly reaches TP and then reverses.

        A broker-side TP remains the primary exit. This fallback prevents a
        position from giving back a near-complete target run merely because the
        market turns a few ticks before the exact TP price.
        """
        meta = record.metadata or {}
        if not self._is_strategy_radar_managed(record):
            return None
        entry = float(record.entry_price or pos.price_open or 0.0)
        target = float(pos.tp or record.take_profit or 0.0)
        risk = float(meta.get("initial_risk_distance") or abs(entry - float(record.stop_loss or pos.sl or 0.0)))
        if not all(math.isfinite(value) and value > 0 for value in (entry, target, risk)):
            return None

        direction = str(getattr(record.direction, "value", record.direction)).casefold()
        if direction == "buy":
            current = float(quote.bid)
            if target <= entry:
                return None
            previous_best = float(meta.get("target_capture_best_price") or entry)
            best = max(entry, previous_best, current)
            near_target = best >= target - risk * float(
                getattr(self.settings, "autonomous_demo_tp_near_target_r", 0.10)
            )
            reversal_distance = best - current
            still_profitable = current > entry
        elif direction == "sell":
            current = float(quote.ask)
            if target >= entry:
                return None
            previous_best = float(meta.get("target_capture_best_price") or entry)
            best = min(entry, previous_best, current)
            near_target = best <= target + risk * float(
                getattr(self.settings, "autonomous_demo_tp_near_target_r", 0.10)
            )
            reversal_distance = current - best
            still_profitable = current < entry
        else:
            return None

        meta["target_capture_best_price"] = round(best, 5)
        meta["target_capture_near_seen"] = bool(
            meta.get("target_capture_near_seen") or near_target
        )
        meta["target_capture_last_quote_at"] = datetime.now(timezone.utc).isoformat()
        if not meta["target_capture_near_seen"] or not still_profitable:
            return None

        reversal_r = max(
            0.05,
            float(getattr(self.settings, "autonomous_demo_tp_reversal_r", 0.15)),
        )
        spread_buffer = max(0.0, float(getattr(quote, "spread_price", 0.0))) * 2.0
        required_reversal = max(risk * reversal_r, spread_buffer)
        if reversal_distance + 1e-9 >= required_reversal:
            return "near_take_profit_reversal_profit_capture"
        return None

    async def _manage_trailing_stop(self, pos, record: TradeRecord) -> None:
        if not self.settings.enable_trailing_stop:
            return
        meta = record.metadata or {}
        init_risk = float(meta.get("initial_risk_distance") or 0.0)
        if init_risk <= 0:
            return
        atr = float(meta.get("atr") or init_risk * 0.6)
        point = float(meta.get("point") or 0.01)
        digits = int(meta.get("digits") or 2)
        min_step = max(point * 5.0, init_risk * 0.05)
        be_trigger = init_risk * float(self.settings.breakeven_trigger_r)
        trail_dist = max(atr * float(self.settings.trailing_stop_atr_multiplier), init_risk * 0.5)
        entry = float(pos.price_open)
        current = float(pos.price_current)
        cur_sl = pos.sl

        new_sl: float | None = None
        if pos.type == "buy":
            profit_dist = current - entry
            if profit_dist >= be_trigger:
                be_sl = round(entry + min_step, digits)
                trail_sl = round(current - trail_dist, digits)
                candidate = max(be_sl, trail_sl)
                if cur_sl is None or candidate > cur_sl + min_step:
                    new_sl = candidate
        else:
            profit_dist = entry - current
            if profit_dist >= be_trigger:
                be_sl = round(entry - min_step, digits)
                trail_sl = round(current + trail_dist, digits)
                candidate = min(be_sl, trail_sl)
                if cur_sl is None or candidate < cur_sl - min_step:
                    new_sl = candidate

        if new_sl is not None:
            try:
                await self.broker.modify_position(pos.ticket, stop_loss=new_sl, take_profit=pos.tp)
                record.stop_loss = new_sl
                changed_at = datetime.now(timezone.utc).isoformat()
                meta["trailing_sl_updated_at"] = changed_at
                history = meta.setdefault("stop_management_history", [])
                if isinstance(history, list):
                    history.append({
                        "at": changed_at,
                        "actor": "bullionyx",
                        "reason": "break_even_or_atr_trailing",
                        "previous_stop_loss": cur_sl,
                        "new_stop_loss": new_sl,
                        "market_price": current,
                        "entry_price": entry,
                        "initial_risk_distance": init_risk,
                    })
                    del history[:-100]
                record.metadata = meta
                log.info("Trailing/BE SL updated for ticket=%s: %s -> %.2f", pos.ticket, cur_sl, new_sl)
            except BrokerError as exc:
                log.debug("Could not update trailing SL for ticket=%s: %s", pos.ticket, exc)

    async def close_position(self, trade_id: str, reason: str = "manual_close") -> TradeRecord | None:
        record = await self.journal.get_by_id(trade_id)
        if not record or record.status != TradeStatus.OPEN:
            return None
        if not self.broker or not record.broker_position_ticket:
            return None
        safety_reason = await self._demo_write_block_reason()
        if safety_reason:
            log.warning("Position close blocked for %s: %s", trade_id, safety_reason)
            return None
        already_connected = await self.broker.is_connected()
        if not already_connected:
            await self.broker.connect()
        try:
            order = await self.broker.close_position(
                position_ticket=record.broker_position_ticket,
                comment=f"BYX close {reason}",
            )
            now = datetime.now(timezone.utc)
            meta = record.metadata or {}
            intervention_actor = (
                "manual"
                if str(reason).casefold().startswith(("manual", "client", "mobile", "web", "user"))
                else "bullionyx"
            )
            close_events = meta.setdefault("close_events", [])
            if isinstance(close_events, list):
                close_events.append({
                    "at": now.isoformat(),
                    "actor": intervention_actor,
                    "reason": str(reason),
                    "volume": float(order.volume or 0.0),
                    "price": float(order.price_open),
                })
                del close_events[:-100]
            meta["last_close_actor"] = intervention_actor
            meta["last_close_reason"] = str(reason)
            record.metadata = meta
            digits = int(meta.get("digits") or 2)
            closed_volume = float(order.volume or 0.0)
            if not math.isfinite(closed_volume) or closed_volume <= 0:
                raise BrokerError("Broker close returned no verified executed volume; position remains under reconciliation.")
            if closed_volume > record.position_size_lots + 1e-8:
                raise BrokerError("Broker close fill exceeds the journalled remaining volume; reconciliation required.")
            remaining_volume = max(0.0, float(record.position_size_lots) - closed_volume)
            is_partial_close = str(order.state).lower() in {"partial", "partially_filled"} or remaining_volume > 1e-8
            record.close_price = round(order.price_open, digits)
            record.closed_at = now if not is_partial_close else None
            record.exit_reason = f"{reason} (partial close)" if is_partial_close else reason
            if is_partial_close:
                record.status = TradeStatus.OPEN
                record.position_size_lots = remaining_volume
            else:
                record.status = TradeStatus.CLOSED
            opened_at = _aware(record.filled_at or record.created_at)
            record.duration_minutes = max(0, int((now - opened_at).total_seconds() // 60))
            contract_size = float(meta.get("usd_per_unit") or meta.get("contract_size") or 100.0)
            point = float(meta.get("point") or 0.01)
            if record.entry_price is not None:
                diff = (
                    (record.close_price - record.entry_price)
                    if record.direction == TradeDirection.BUY
                    else (record.entry_price - record.close_price)
                )
                partial_pnl = round(diff * closed_volume * contract_size, 2)
                record.pnl_usd = round(float(record.pnl_usd or 0.0) + partial_pnl, 2)
                record.pnl_pips = round(diff / point, 1) if point > 0 else 0.0
            try:
                deals = await self.broker.get_history_deals(
                    start_time=opened_at - timedelta(minutes=5),
                    end_time=now + timedelta(minutes=1),
                )
                out_deals = [
                    d for d in deals
                    if d.entry in {"out", "inout", "out_by"} and str(d.position_id) == str(record.broker_position_ticket)
                ]
                if out_deals:
                    gross = sum(d.profit for d in out_deals)
                    swap = sum(d.swap for d in out_deals)
                    comm = sum(d.commission for d in out_deals)
                    fees = sum(float(getattr(d, "fee", 0.0) or 0.0) for d in out_deals)
                    record.pnl_usd = round(gross + swap + comm + fees, 2)
                    meta["swap"] = round(swap, 2)
                    meta["commission"] = round(comm, 2)
                    meta["fees"] = round(fees, 2)
            except Exception:
                pass
            await self.journal.update(record)
            log.info(
                "Position close reconciled: trade_id=%s state=%s closed_volume=%.4f remaining_volume=%.4f pnl=%.2f USD (%s)",
                trade_id, record.status.value, closed_volume, remaining_volume,
                record.pnl_usd or 0.0, reason,
            )
            return record
        finally:
            if not already_connected:
                await self.broker.disconnect()

    # ------------------------------------------------------------------
    # Autonomous mode (persisted in journal)
    # ------------------------------------------------------------------
    def is_auto_mode(self) -> bool:
        persisted = self.journal.get_state("auto_mode", None)
        if persisted is not None:
            self._auto_mode = bool(persisted)
        return self._auto_mode

    def enable_auto_mode(self) -> None:
        if self.settings.broker_type == "mt5_live" and not self.settings.allow_live_trading:
            raise BrokerError("Autonomous mode refused on mt5_live while ALLOW_LIVE_TRADING=false")
        self._auto_mode = True
        self.journal.set_state("auto_mode", True)
        log.warning("AUTONOMOUS MODE ENABLED (demo/mock risk limits remain strictly enforced)")

    def disable_auto_mode(self) -> None:
        self._auto_mode = False
        self.journal.set_state("auto_mode", False)
        log.info("Autonomous mode disabled -- human approval required")
