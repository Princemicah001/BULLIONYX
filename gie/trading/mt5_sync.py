"""Authoritative MT5 deal-history synchronization and reconciliation.

This module never places, modifies, or closes orders. It reads MT5 positions,
pending orders, account information and history deals, then idempotently
reconciles the local journal from broker-reported facts.
"""
from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from ..config import get_settings
from .types import (
    BrokerAccount,
    BrokerDeal,
    BrokerPosition,
    PerformanceMetrics,
    TradeDirection,
    TradeRecord,
    TradeStatus,
)

log = logging.getLogger(__name__)

CLOSING_ENTRIES = frozenset({"out", "inout", "out_by"})
OPEN_ENTRIES = frozenset({"in"})
XAUUSD_CANONICAL = "XAUUSD"


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _deal_pnl(deal: BrokerDeal) -> float:
    """Broker net deal contribution including profit, swap, commission and fee."""
    return (
        float(deal.profit)
        + float(deal.swap)
        + float(deal.commission)
        + float(deal.fee)
    )


def _group_deals(deals: Iterable[BrokerDeal]) -> dict[str, list[BrokerDeal]]:
    grouped: dict[str, list[BrokerDeal]] = defaultdict(list)
    for deal in deals:
        if str(deal.symbol).upper().replace("/", "").startswith("XAUUSD"):
            grouped[str(deal.position_id)].append(deal)
    for rows in grouped.values():
        rows.sort(key=lambda d: (_aware(d.time) or datetime.min.replace(tzinfo=timezone.utc), str(d.ticket)))
    return dict(grouped)


def _position_direction(rows: list[BrokerDeal]) -> TradeDirection:
    entries = [d for d in rows if d.entry in OPEN_ENTRIES]
    if entries:
        return TradeDirection.BUY if entries[0].type.lower() == "buy" else TradeDirection.SELL
    exits = [d for d in rows if d.entry in CLOSING_ENTRIES]
    if exits:
        # An exit deal is the opposite side of the position being closed.
        return TradeDirection.BUY if exits[0].type.lower() == "sell" else TradeDirection.SELL
    return TradeDirection.NO_TRADE


def _weighted_price(rows: list[BrokerDeal]) -> float | None:
    valid = [d for d in rows if d.volume > 0 and math.isfinite(d.price)]
    volume = sum(float(d.volume) for d in valid)
    if volume <= 0:
        return None
    return sum(float(d.price) * float(d.volume) for d in valid) / volume


def _exit_reason(rows: list[BrokerDeal]) -> str:
    closing = [d for d in rows if d.entry in CLOSING_ENTRIES]
    if not closing:
        return "broker_closed"
    latest = max(closing, key=lambda d: _aware(d.time) or datetime.min.replace(tzinfo=timezone.utc))
    reason = (latest.reason or "").strip()
    comment = (latest.comment or "").strip()
    if reason:
        return reason.upper()
    if comment:
        low = comment.lower()
        if "take" in low or "tp" in low:
            return "TP"
        if "stop" in low or "sl" in low:
            return "SL"
        if "manual" in low or "client" in low:
            return "MANUAL"
        return comment[:80]
    return "BROKER"


def _record_refs(record: TradeRecord) -> set[str]:
    refs = {
        str(value).strip()
        for value in (
            record.broker_position_ticket,
            record.broker_order_id,
            record.open_order_id,
            (record.metadata or {}).get("mt5_position_id"),
        )
        if value not in (None, "")
    }
    return refs


def _group_refs(position_id: str, rows: list[BrokerDeal]) -> set[str]:
    refs = {str(position_id)}
    for deal in rows:
        refs.add(str(deal.ticket))
        refs.add(str(deal.order))
        refs.add(str(deal.position_id))
    return refs


def _account_snapshot(account: BrokerAccount) -> dict[str, Any]:
    return {
        "login": str(account.login),
        "server": account.server,
        "currency": account.currency,
        "balance": float(account.balance),
        "equity": float(account.equity),
        "profit": float(account.profit),
        "margin": float(account.margin),
        "free_margin": float(account.free_margin),
        "margin_level": account.margin_level,
        "trade_allowed": bool(account.trade_allowed),
        "updated_at": (_aware(account.updated_at) or datetime.now(timezone.utc)).isoformat(),
        "source": "MT5 account_info()",
    }


def compute_mt5_metrics_from_deals(
    deals: list[BrokerDeal],
    open_position_ids: Iterable[str | int] = (),
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    initial_equity: float = 10000.0,
    account_snapshot: dict[str, Any] | None = None,
) -> PerformanceMetrics:
    """Calculate metrics from completed MT5 positions, deduplicated by position_id.

    A position contributes once, only after MT5 reports at least one closing
    deal and the position is absent from the live positions snapshot. Net P&L
    includes every deal associated with that position (including entry-side
    commission), while metadata separately exposes closing-deal P&L.
    """
    active = {str(value) for value in open_position_ids}
    groups = _group_deals(deals)
    completed: list[dict[str, Any]] = []

    start = _aware(period_start)
    end = _aware(period_end)
    for position_id, rows in groups.items():
        closing = [d for d in rows if d.entry in CLOSING_ENTRIES]
        if not closing or position_id in active:
            continue
        close_time = max(
            (_aware(d.time) for d in closing if _aware(d.time) is not None),
            default=None,
        )
        if close_time is None:
            continue
        if start and close_time < start:
            continue
        if end and close_time > end:
            continue

        opening = [d for d in rows if d.entry in OPEN_ENTRIES]
        direction = _position_direction(rows)
        entry_price = _weighted_price(opening)
        close_price = float(max(
            closing,
            key=lambda d: _aware(d.time) or datetime.min.replace(tzinfo=timezone.utc),
        ).price)
        total_pnl = round(sum(_deal_pnl(d) for d in rows), 2)
        closing_pnl = round(sum(_deal_pnl(d) for d in closing), 2)
        completed.append({
            "position_id": position_id,
            "close_time": close_time,
            "direction": direction.value,
            "entry_price": entry_price,
            "close_price": close_price,
            "pnl": total_pnl,
            "closing_deal_pnl": closing_pnl,
        })

    completed.sort(key=lambda row: (row["close_time"], row["position_id"]))
    pnl_values = [float(row["pnl"]) for row in completed]
    winners = [pnl for pnl in pnl_values if pnl > 0]
    losers = [pnl for pnl in pnl_values if pnl < 0]
    breakeven = [pnl for pnl in pnl_values if pnl == 0]
    total_pnl = sum(pnl_values)
    gross_profit = sum(winners)
    gross_loss = abs(sum(losers))
    win_rate = len(winners) / len(completed) if completed else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (999.99 if gross_profit > 0 else 0.0)
    average_win = gross_profit / len(winners) if winners else 0.0
    average_loss = gross_loss / len(losers) if losers else 0.0
    average_pnl = total_pnl / len(completed) if completed else 0.0
    expectancy = average_pnl if completed else 0.0

    base_equity = max(float(initial_equity or 10000.0), 1.0)
    equity = base_equity
    peak = base_equity
    max_drawdown = 0.0
    max_drawdown_pct = 0.0
    equity_curve: list[dict[str, Any]] = [{
        "at": completed[0]["close_time"].isoformat() if completed else datetime.now(timezone.utc).isoformat(),
        "equity": round(equity, 2),
        "event": "anchor",
        "position_id": None,
        "pnl_usd": 0.0,
    }]

    by_direction: dict[str, int] = {}
    max_wins = max_losses = current_wins = current_losses = 0
    daily_pnl: dict[str, float] = defaultdict(float)
    daily_date: dict[str, datetime] = {}
    for row in completed:
        pnl = float(row["pnl"])
        equity += pnl
        peak = max(peak, equity)
        drawdown = max(0.0, peak - equity)
        drawdown_pct = (drawdown / peak * 100.0) if peak > 0 else 0.0
        max_drawdown = max(max_drawdown, drawdown)
        max_drawdown_pct = max(max_drawdown_pct, drawdown_pct)
        direction = str(row["direction"])
        by_direction[direction] = by_direction.get(direction, 0) + 1
        day = row["close_time"].date().isoformat()
        daily_pnl[day] += pnl
        daily_date[day] = row["close_time"]
        if pnl > 0:
            current_wins += 1
            current_losses = 0
            max_wins = max(max_wins, current_wins)
        elif pnl < 0:
            current_losses += 1
            current_wins = 0
            max_losses = max(max_losses, current_losses)
        else:
            current_wins = current_losses = 0
        equity_curve.append({
            "at": row["close_time"].isoformat(),
            "equity": round(equity, 2),
            "event": "closed_position",
            "position_id": row["position_id"],
            "pnl_usd": round(pnl, 2),
        })

    # Daily realized returns use each day's opening reconstructed equity,
    # not one fixed denominator for every day. Fewer than two days => undefined.
    daily_returns: list[float] = []
    daily_equity = base_equity
    for day in sorted(daily_pnl):
        opening_equity = max(daily_equity, 1.0)
        daily_returns.append(daily_pnl[day] / opening_equity)
        daily_equity += daily_pnl[day]
    if len(daily_returns) >= 2:
        mean_return = sum(daily_returns) / len(daily_returns)
        variance = sum((value - mean_return) ** 2 for value in daily_returns) / len(daily_returns)
        std_return = math.sqrt(variance)
        sharpe = mean_return / std_return * math.sqrt(252.0) if std_return > 0 else None
    else:
        sharpe = None

    account = account_snapshot or {}
    broker_balance = account.get("balance")
    reconstructed_final = round(equity, 2)
    balance_delta = (
        round(float(broker_balance) - reconstructed_final, 2)
        if broker_balance is not None else None
    )
    metadata = {
        "source": "MT5 history_deals_get",
        "closed_positions": len(completed),
        "synced_deals": len(deals),
        "open_broker_positions": len(active),
        "initial_equity": round(base_equity, 2),
        "reconstructed_final_equity": reconstructed_final,
        "closing_deal_pnl_usd": round(sum(row["closing_deal_pnl"] for row in completed), 2),
        "broker_account": account,
        "broker_balance_minus_reconstructed_equity": balance_delta,
        "equity_baseline_method": (
            "First-sync broker balance less net synced XAUUSD position P&L over the "
            "configured history lookback. Deposits, withdrawals and non-XAUUSD "
            "account activity remain visible in the broker-balance difference."
        ),
        "equity_curve": equity_curve,
        "sharpe_method": "annualized daily realized returns using each day's opening reconstructed equity; undefined with fewer than two trading days",
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }
    return PerformanceMetrics(
        period_start=period_start,
        period_end=period_end,
        total_trades=len(completed),
        winning_trades=len(winners),
        losing_trades=len(losers),
        breakeven_trades=len(breakeven),
        win_rate=round(win_rate, 4),
        total_pnl_usd=round(total_pnl, 2),
        gross_profit_usd=round(gross_profit, 2),
        gross_loss_usd=round(gross_loss, 2),
        profit_factor=round(profit_factor, 4),
        average_win_usd=round(average_win, 2),
        average_loss_usd=round(average_loss, 2),
        average_pnl_usd=round(average_pnl, 2),
        max_drawdown_usd=round(max_drawdown, 2),
        max_drawdown_pct=round(max_drawdown_pct, 4),
        expectancy_usd=round(expectancy, 2),
        average_rr_ratio=0.0,
        sharpe_ratio=round(sharpe, 4) if sharpe is not None else None,
        max_consecutive_losses=max_losses,
        max_consecutive_wins=max_wins,
        trades_by_direction=by_direction,
        trades_by_condition={"broker_history": len(completed)} if completed else {},
        metadata=metadata,
    )


class MT5TradeSynchronizer:
    """Read-only MT5 history synchronizer with idempotent journal reconciliation."""

    def __init__(self, broker: Any, journal: Any, settings: Any | None = None):
        self.broker = broker
        self.journal = journal
        self.settings = settings or get_settings()
        self._lock = asyncio.Lock()

    async def sync_once(self) -> dict[str, Any]:
        if self._lock.locked():
            return {"status": "busy"}
        async with self._lock:
            return await self._sync_once_locked()

    async def _sync_once_locked(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        if not await self.broker.is_connected():
            await self.broker.connect()
        if not await self.broker.is_connected():
            raise RuntimeError("MT5 broker heartbeat failed; refusing to reconcile account state.")

        account: BrokerAccount = await self.broker.get_account()
        expected_server = str(getattr(self.settings, "mt5_server", "") or "").strip()
        actual_server = str(account.server or "").strip()
        if getattr(self.settings, "broker_type", "") == "mt5_demo":
            if not expected_server or actual_server.casefold() != expected_server.casefold():
                raise RuntimeError(
                    f"MT5 sync account-server mismatch: expected {expected_server!r}, "
                    f"received {actual_server!r}."
                )
            if not bool(getattr(self.broker, "demo_only", False)):
                raise RuntimeError("MT5 history sync refused: active MT5 broker is not demo-only.")

        # A successful live snapshot is required before any missing-position
        # journal rows can be reconciled. API errors abort the cycle unchanged.
        positions: list[BrokerPosition] = await self.broker.get_positions(XAUUSD_CANONICAL)
        pending_orders = await self.broker.get_orders(XAUUSD_CANONICAL)
        previous = self.journal.get_state("mt5_sync_status", {}) or {}
        last_success = _aware(
            datetime.fromisoformat(previous["last_success_at"])
            if isinstance(previous, dict) and previous.get("last_success_at")
            else None
        )
        lookback_days = max(30, int(getattr(self.settings, "mt5_history_lookback_days", 365)))
        interval_overlap = timedelta(hours=48)
        history_start = now - timedelta(days=lookback_days)
        if last_success is not None:
            history_start = max(history_start, last_success - interval_overlap)

        open_records = await self.journal.get_open_trades()
        for record in open_records:
            opened = _aware(record.filled_at or record.created_at)
            if opened is not None:
                history_start = min(history_start, opened - timedelta(hours=1))

        history: list[BrokerDeal] = await self.broker.get_history_deals(
            start_time=history_start,
            end_time=now,
            symbol=XAUUSD_CANONICAL,
        )
        # Persist first, then reconcile from the durable complete set. Every
        # re-fetch is an upsert keyed by the immutable MT5 deal ticket.
        rows_upserted = self.journal.upsert_mt5_deals(history)
        targeted_history_deals_received = 0
        targeted_deal_rows_upserted = 0
        all_deals = self.journal.get_mt5_deals(symbol=XAUUSD_CANONICAL)
        grouped = _group_deals(all_deals)

        live_positions = {str(position.ticket): position for position in positions}
        pending_ids = {str(order.ticket) for order in pending_orders}

        # MT5 history uses POSITION_IDENTIFIER, which can differ from the
        # current POSITION_TICKET after broker-side service operations. Keep
        # both identifiers and correlate them through opening deal order IDs.
        active_ids = {
            str(position.position_id or position.ticket)
            for position in positions
        }
        active_reference_ids: set[str] = set()
        for position in positions:
            active_reference_ids.add(str(position.ticket))
            active_reference_ids.add(str(position.position_id or position.ticket))
        active_history_ids: set[str] = set(active_ids)
        for position_id, rows in grouped.items():
            references = _group_refs(position_id, rows)
            if references & active_reference_ids:
                active_history_ids.add(position_id)
                active_reference_ids.update(references)

        all_records: list[TradeRecord] = await self.journal.get_all(limit=50000)
        missing_history: list[str] = []
        missing_history_details: list[dict[str, Any]] = []
        closed_updated = 0
        imported_closed = 0
        partial_positions = 0

        # Attach the stable POSITION_IDENTIFIER to local active rows. This
        # makes the later monitor lookup robust when ticket != identifier.
        for position in positions:
            candidate_refs = {
                str(position.ticket),
                str(position.position_id or position.ticket),
            }
            linked_group = next(
                (
                    (position_id, rows)
                    for position_id, rows in grouped.items()
                    if candidate_refs & _group_refs(position_id, rows)
                ),
                None,
            )
            history_position_id = (
                linked_group[0]
                if linked_group is not None
                else str(position.position_id or position.ticket)
            )
            if linked_group is not None:
                candidate_refs.update(_group_refs(linked_group[0], linked_group[1]))
                active_reference_ids.update(candidate_refs)
                active_history_ids.add(linked_group[0])
            for record in all_records:
                if (
                    record.status not in {
                        TradeStatus.OPEN, TradeStatus.FILLED, TradeStatus.SUBMITTED
                    }
                    or not (_record_refs(record) & candidate_refs)
                ):
                    continue
                record.metadata = record.metadata or {}
                record.metadata["mt5_position_id"] = history_position_id
                record.broker_position_ticket = str(position.ticket)
                await self.journal.update(record)

        # Reconcile each position with broker exit-deal evidence.
        for position_id, rows in grouped.items():
            closing = [deal for deal in rows if deal.entry in CLOSING_ENTRIES]
            if not closing:
                continue
            if position_id in active_history_ids:
                partial_positions += 1
                continue
            references = _group_refs(position_id, rows)
            matches = [
                record for record in all_records
                if str(record.symbol).upper().replace("/", "").startswith("XAUUSD")
                and bool(_record_refs(record) & references)
                and record.status in {
                    TradeStatus.OPEN, TradeStatus.FILLED, TradeStatus.SUBMITTED, TradeStatus.CLOSED
                }
            ]
            if not matches:
                record = self._record_from_history(position_id, rows)
                await self.journal.write(record)
                all_records.append(record)
                imported_closed += 1
                log.info(
                    "Imported closed MT5 position %s from %d broker deals; net P&L=%.2f",
                    position_id, len(rows), float(record.pnl_usd or 0.0),
                )
                continue

            # Update all still-open local rows referencing this broker position,
            # but leave already-closed duplicate audit rows untouched.
            open_matches = [
                record for record in matches
                if record.status in {TradeStatus.OPEN, TradeStatus.FILLED, TradeStatus.SUBMITTED}
            ]
            targets = open_matches or [max(matches, key=lambda row: _aware(row.created_at) or now)]
            for record in targets:
                self._apply_history_to_record(record, position_id, rows)
                await self.journal.update(record)
                closed_updated += 1

        # Refresh the open list after applying history-backed closures above;
        # otherwise stale in-memory objects could overwrite newly reconciled P&L.
        open_records = await self.journal.get_open_trades()
        all_records = await self.journal.get_all(limit=50000)
        review_records = [
            record for record in all_records
            if record.status == TradeStatus.CLOSED
            and (record.metadata or {}).get("mt5_reconciliation_status") == "needs_review"
        ]
        reconciliation_candidates = open_records + [
            record for record in review_records
            if record.trade_id not in {item.trade_id for item in open_records}
        ]

        # Reconcile local open rows and previously marked review rows. Review
        # rows remain eligible for targeted history lookup until broker facts
        # arrive; they must not be silently abandoned after one failed poll.
        for record in reconciliation_candidates:
            refs = _record_refs(record)
            if not refs:
                continue
            if refs & active_reference_ids or refs & pending_ids:
                continue

            # A local broker_order_id may be different from the current MT5
            # position ticket. Match by every observed order/deal/position ID.
            matching_groups = [
                (position_id, rows)
                for position_id, rows in grouped.items()
                if refs & _group_refs(position_id, rows)
            ]
            targeted_query_results: list[dict[str, Any]] = []
            matched_closure = next(
                (
                    (position_id, rows)
                    for position_id, rows in matching_groups
                    if any(deal.entry in CLOSING_ENTRIES for deal in rows)
                ),
                None,
            )

            # Targeted history lookup is the authoritative fallback for a
            # missing journal position. MT5 filters this by DEAL_POSITION_ID
            # (POSITION_IDENTIFIER), not by an order ticket.
            if matched_closure is None:
                candidate_position_ids = []
                for candidate in (
                    (record.metadata or {}).get("mt5_position_id"),
                    record.broker_position_ticket,
                ):
                    value = str(candidate).strip() if candidate not in (None, "") else ""
                    if value and value not in candidate_position_ids:
                        candidate_position_ids.append(value)
                opened_at = _aware(record.filled_at or record.created_at)
                targeted_start = (
                    opened_at - timedelta(hours=1)
                    if opened_at is not None else history_start
                )
                for candidate in candidate_position_ids:
                    try:
                        position_deals = await self.broker.get_history_deals(
                            start_time=targeted_start,
                            end_time=now,
                            symbol=XAUUSD_CANONICAL,
                            position_id=candidate,
                        )
                    except TypeError:
                        # Compatibility with third-party test adapters which
                        # have not implemented the optional position filter.
                        log.debug(
                            "Broker history adapter does not support position_id filtering."
                        )
                        break
                    except Exception:
                        log.exception(
                            "MT5 position-specific history lookup failed for position %s; "
                            "aborting this sync cycle without ghost closure.",
                            candidate,
                        )
                        raise
                    if not position_deals:
                        targeted_query_results.append({
                            "position_id": candidate,
                            "deals_received": 0,
                            "closing_deals_received": 0,
                            "deal_ids": [],
                        })
                        continue
                    targeted_query_results.append({
                        "position_id": candidate,
                        "deals_received": len(position_deals),
                        "closing_deals_received": sum(
                            1 for deal in position_deals
                            if deal.entry in CLOSING_ENTRIES
                        ),
                        "deal_ids": [str(deal.ticket) for deal in position_deals[:50]],
                    })
                    targeted_history_deals_received += len(position_deals)
                    targeted_deal_rows_upserted += self.journal.upsert_mt5_deals(position_deals)
                    targeted_groups = _group_deals(position_deals)
                    for targeted_id, targeted_rows in targeted_groups.items():
                        grouped[targeted_id] = targeted_rows
                        if (
                            _record_refs(record) & _group_refs(targeted_id, targeted_rows)
                            and any(
                                deal.entry in CLOSING_ENTRIES
                                for deal in targeted_rows
                            )
                        ):
                            matched_closure = (targeted_id, targeted_rows)
                            break
                    if matched_closure is not None:
                        break

            if matched_closure is not None:
                position_id, rows = matched_closure
                self._apply_history_to_record(record, position_id, rows)
                await self.journal.update(record)
            else:
                record.metadata = record.metadata or {}
                was_already_flagged_needs_review = (
                    record.metadata.get("mt5_reconciliation_status") == "needs_review"
                )
                record.status = TradeStatus.CLOSED
                if record.closed_at is None or record.metadata.get("mt5_reconciliation_status") != "needs_review":
                    record.closed_at = now
                record.exit_reason = "BROKER_CLOSED_HISTORY_UNMATCHED"
                record.pnl_usd = None
                record.close_price = None
                record.metadata.update({
                    "mt5_reconciliation_status": "needs_review",
                    "mt5_reconciliation_note": (
                        "MT5 no longer reports this position or a pending order, but "
                        "history_deals_get returned no matching closing deal. No P&L "
                        "or close price has been invented; the row will be retried on "
                        "the next history sync."
                    ),
                    "mt5_last_reconciled_at": now.isoformat(),
                })
                await self.journal.update(record)
                missing_history.append(str(record.broker_position_ticket or record.trade_id))
                related_deal_groups = []
                record_references = _record_refs(record)
                for related_position_id, related_rows in grouped.items():
                    related_refs = _group_refs(related_position_id, related_rows)
                    if record_references & related_refs:
                        related_deal_groups.append({
                            "position_id": str(related_position_id),
                            "deal_count": len(related_rows),
                            "deal_ids": [str(deal.ticket) for deal in related_rows[:50]],
                            "deal_entries": [str(deal.entry) for deal in related_rows[:50]],
                            "order_ids": sorted({
                                str(deal.order) for deal in related_rows if deal.order not in (None, "")
                            }),
                        })
                missing_history_details.append({
                    "trade_id": record.trade_id,
                    "proposal_id": record.proposal_id,
                    "symbol": record.symbol,
                    "direction": record.direction.value,
                    "journal_status": record.status.value,
                    "broker_position_ticket": record.broker_position_ticket,
                    "broker_order_id": record.broker_order_id,
                    "open_order_id": record.open_order_id,
                    "mt5_position_id": (record.metadata or {}).get("mt5_position_id"),
                    "entry_price": record.entry_price,
                    "volume": record.position_size_lots,
                    "filled_at": record.filled_at.isoformat() if record.filled_at else None,
                    "created_at": record.created_at.isoformat() if record.created_at else None,
                    "closed_at": record.closed_at.isoformat() if record.closed_at else None,
                    "exit_reason": record.exit_reason,
                    "targeted_history_queries": targeted_query_results,
                    "stored_deal_groups": related_deal_groups,
                    "note": (
                        "The live MT5 snapshot contains neither this position nor a pending order, "
                        "and no matching closing deal has been confirmed."
                    ),
                })
                message = (
                    "MT5 position %s is absent from live positions but has no closing deal; "
                    "journal row %s remains needs_review with NULL P&L."
                )
                if was_already_flagged_needs_review:
                    log.debug(message, record.broker_position_ticket, record.trade_id)
                else:
                    log.warning(message, record.broker_position_ticket, record.trade_id)

        snapshot = _account_snapshot(account)
        baseline = self.journal.get_state("mt5_sync_initial_equity", None)
        if baseline is None:
            closed_deals_by_position = [
                rows for position_id, rows in grouped.items()
                if position_id not in active_history_ids
                and any(deal.entry in CLOSING_ENTRIES for deal in rows)
            ]
            historical_net = sum(_deal_pnl(deal) for rows in closed_deals_by_position for deal in rows)
            baseline = max(1.0, float(account.balance) - historical_net)
            self.journal.set_state("mt5_sync_initial_equity", round(baseline, 2))

        status = {
            "status": "healthy" if not missing_history else "degraded",
            "last_success_at": now.isoformat(),
            "history_start": history_start.isoformat(),
            "history_end": now.isoformat(),
            "history_deals_received": len(history) + targeted_history_deals_received,
            "bulk_history_deals_received": len(history),
            "targeted_history_deals_received": targeted_history_deals_received,
            "deal_rows_upserted": rows_upserted + targeted_deal_rows_upserted,
            "persisted_deal_count": len(self.journal.get_mt5_deals(symbol=XAUUSD_CANONICAL)),
            "open_positions": len(positions),
            "open_position_ids": sorted(active_history_ids),
            "open_position_tickets": sorted(live_positions),
            "pending_order_ids": sorted(pending_ids),
            "closed_journal_rows_updated": closed_updated,
            "closed_positions_imported": imported_closed,
            "partial_positions_with_exit_deals": partial_positions,
            "positions_missing_history": missing_history,
            "positions_missing_history_details": missing_history_details,
            "account": snapshot,
            "initial_equity_anchor": float(baseline),
        }
        self.journal.set_state("mt5_sync_status", status)
        # Free slots for broker-confirmed closed trades even while other
        # XAUUSD positions remain open. Also reconcile aged unfilled claims.
        self._reconcile_unfilled_symbol_reservations(
            positions, pending_orders, history, now, records=all_records
        )
        log.info(
            "MT5 sync complete: received=%d (bulk=%d targeted=%d) upserted=%d "
            "live_positions=%d closed_updated=%d imported_closed=%d missing_history=%d "
            "balance=%.2f equity=%.2f broker_profit=%.2f",
            len(history) + targeted_history_deals_received, len(history),
            targeted_history_deals_received, rows_upserted + targeted_deal_rows_upserted,
            len(positions), closed_updated, imported_closed, len(missing_history),
            account.balance, account.equity, account.profit,
        )
        return status

    def _reconcile_unfilled_symbol_reservations(
        self,
        positions: list[BrokerPosition],
        pending_orders: list,
        history: list[BrokerDeal],
        now: datetime,
        *,
        records: list[TradeRecord] | None = None,
    ) -> None:
        """Release only capacity slots whose broker exposure is confirmed absent.

        Several active XAUUSD positions may own separate symbol reservations.
        A closed journal record frees its own slot while other positions remain
        open. A reservation without a matching closed record is released only
        after an aged, flat broker snapshot shows no matching entry deal.
        """
        active_claims = self.journal.list_active_symbol_claims()
        if not active_claims:
            return

        gold_positions = [
            position for position in positions
            if str(position.symbol).upper().replace("/", "") == XAUUSD_CANONICAL
        ]
        gold_orders = [
            order for order in pending_orders
            if str(getattr(order, "symbol", "")).upper().replace("/", "") == XAUUSD_CANONICAL
        ]
        record_by_proposal = {
            str(record.proposal_id): record
            for record in (records or [])
            if getattr(record, "proposal_id", None)
        }

        strategy_magics = {202601, 202602}
        for claim in active_claims:
            proposal_id = str(claim.get("proposal_id") or "")
            symbol = str(claim.get("symbol") or XAUUSD_CANONICAL).upper().replace("/", "")
            if symbol != XAUUSD_CANONICAL or not proposal_id:
                continue

            record = record_by_proposal.get(proposal_id)
            if record is not None and record.status == TradeStatus.CLOSED:
                self.journal.release_execution_symbol(proposal_id)
                self.journal.finish_execution_claim(
                    proposal_id,
                    "reconciled_position_closed",
                    {
                        "reconciled_at": now.isoformat(),
                        "symbol": XAUUSD_CANONICAL,
                        "trade_id": record.trade_id,
                        "reason": "Journal position is closed from broker history; its capacity slot is free.",
                    },
                )
                continue

            # An active position or pending order consumes capacity. Other
            # independently confirmed closed records above can still release.
            if gold_positions or gold_orders:
                continue

            raw_created = claim.get("created_at")
            if isinstance(raw_created, datetime):
                created_at = _aware(raw_created)
            else:
                try:
                    created_at = _aware(
                        datetime.fromisoformat(str(raw_created).replace("Z", "+00:00"))
                    )
                except (TypeError, ValueError):
                    continue

            # Keep reservations while order_send could still be in flight.
            if (now - created_at).total_seconds() < 60.0:
                continue

            # If MT5 history has an entry associated with this claim, retain it
            # until the normal journal reconciliation resolves the position.
            has_matching_entry = False
            for deal in history:
                deal_symbol = str(deal.symbol).upper().replace("/", "")
                comment = str(getattr(deal, "comment", "") or "").upper()
                magic = int(getattr(deal, "magic", 0) or 0)
                deal_time = _aware(deal.time)
                if (
                    deal_symbol == XAUUSD_CANONICAL
                    and (magic in strategy_magics or comment.startswith("BYX"))
                    and deal.entry in {"in", "inout"}
                    and deal_time is not None
                    and deal_time >= created_at - timedelta(seconds=60)
                ):
                    has_matching_entry = True
                    break
            if has_matching_entry:
                continue

            self.journal.release_execution_symbol(proposal_id)
            self.journal.finish_execution_claim(
                proposal_id,
                "reconciled_no_broker_exposure",
                {
                    "reconciled_at": now.isoformat(),
                    "symbol": XAUUSD_CANONICAL,
                    "reason": (
                        "Aged MT5 snapshot shows no XAUUSD position or pending order "
                        "and no matching broker entry deal was found."
                    ),
                },
            )

    def _record_from_history(self, position_id: str, rows: list[BrokerDeal]) -> TradeRecord:
        opening = [deal for deal in rows if deal.entry in OPEN_ENTRIES]
        closing = [deal for deal in rows if deal.entry in CLOSING_ENTRIES]
        first_deal = min(
            rows,
            key=lambda d: _aware(d.time) or datetime.min.replace(tzinfo=timezone.utc),
        )
        first_open = min(
            opening,
            key=lambda d: _aware(d.time) or datetime.min.replace(tzinfo=timezone.utc),
        ) if opening else first_deal
        last_close = max(
            closing,
            key=lambda d: _aware(d.time) or datetime.min.replace(tzinfo=timezone.utc),
        )
        direction = _position_direction(rows)
        entry_price = _weighted_price(opening)
        volume = sum(float(deal.volume) for deal in opening) if opening else sum(
            float(deal.volume) for deal in closing
        )
        pnl = round(sum(_deal_pnl(deal) for deal in rows), 2)
        record = TradeRecord(
            trade_id=f"mt5-{position_id}",
            symbol="XAUUSD",
            direction=direction,
            entry_price=entry_price,
            position_size_lots=volume,
            status=TradeStatus.CLOSED,
            broker_order_id=str(first_open.order),
            broker_position_ticket=str(position_id),
            open_order_id=str(first_open.order),
            close_price=float(last_close.price),
            pnl_usd=pnl,
            created_at=_aware(first_open.time),
            filled_at=_aware(first_open.time),
            closed_at=_aware(last_close.time),
            exit_reason=_exit_reason(rows),
            metadata={},
        )
        self._apply_history_to_record(record, position_id, rows)
        return record

    def _apply_history_to_record(
        self, record: TradeRecord, position_id: str, rows: list[BrokerDeal]
    ) -> None:
        opening = [deal for deal in rows if deal.entry in OPEN_ENTRIES]
        closing = [deal for deal in rows if deal.entry in CLOSING_ENTRIES]
        if not closing:
            raise ValueError(f"Cannot close MT5 position {position_id} without an exit deal.")
        last_close = max(
            closing,
            key=lambda d: _aware(d.time) or datetime.min.replace(tzinfo=timezone.utc),
        )
        first_open = min(
            opening,
            key=lambda d: _aware(d.time) or datetime.min.replace(tzinfo=timezone.utc),
        ) if opening else None
        all_deal_pnl = round(sum(_deal_pnl(deal) for deal in rows), 2)
        closing_pnl = round(sum(_deal_pnl(deal) for deal in closing), 2)
        profit = round(sum(float(deal.profit) for deal in rows), 2)
        swap = round(sum(float(deal.swap) for deal in rows), 2)
        commission = round(sum(float(deal.commission) for deal in rows), 2)
        fees = round(sum(float(deal.fee) for deal in rows), 2)
        point = float((record.metadata or {}).get("point") or 0.01)
        record.symbol = "XAUUSD"
        record.status = TradeStatus.CLOSED
        record.broker_position_ticket = str(position_id)
        if first_open is not None:
            record.broker_order_id = record.broker_order_id or str(first_open.order)
            record.open_order_id = record.open_order_id or str(first_open.order)
            record.entry_price = record.entry_price or _weighted_price(opening)
            record.filled_at = record.filled_at or _aware(first_open.time)
            if record.position_size_lots <= 0:
                record.position_size_lots = sum(float(deal.volume) for deal in opening)
        # Preserve the exact broker-reported deal price; do not round
        # imported history to a guessed default number of digits.
        record.close_price = float(last_close.price)
        record.pnl_usd = all_deal_pnl
        record.closed_at = _aware(last_close.time)
        record.exit_reason = _exit_reason(rows)
        opened_at = _aware(record.filled_at or record.created_at)
        if opened_at is not None and record.closed_at is not None:
            record.duration_minutes = max(
                0, int((record.closed_at - opened_at).total_seconds() // 60)
            )
        if record.entry_price is not None and point > 0:
            price_diff = (
                record.close_price - record.entry_price
                if record.direction == TradeDirection.BUY
                else record.entry_price - record.close_price
            )
            record.pnl_pips = round(price_diff / point, 1)
        record.metadata = record.metadata or {}
        record.metadata.update({
            "source": "mt5_history_deals",
            "mt5_position_id": str(position_id),
            "mt5_deal_ids": sorted({str(deal.ticket) for deal in rows}),
            "mt5_close_deal_ids": sorted({str(deal.ticket) for deal in closing}),
            "mt5_close_deals": [
                {
                    "deal_id": str(deal.ticket),
                    "order_id": str(deal.order),
                    "entry": deal.entry,
                    "price": float(deal.price),
                    "volume": float(deal.volume),
                    "profit": float(deal.profit),
                    "swap": float(deal.swap),
                    "commission": float(deal.commission),
                    "fee": float(deal.fee),
                    "pnl_usd": round(_deal_pnl(deal), 2),
                    "time": (_aware(deal.time) or datetime.now(timezone.utc)).isoformat(),
                    "reason": deal.reason,
                }
                for deal in closing
            ],
            "mt5_pnl_components": {
                "profit": profit,
                "swap": swap,
                "commission": commission,
                "fee": fees,
                "net_total": all_deal_pnl,
                "closing_deal_net": closing_pnl,
            },
            "mt5_reconciliation_status": "complete",
            "mt5_last_reconciled_at": datetime.now(timezone.utc).isoformat(),
        })


async def mt5_sync_loop(
    synchronizer: MT5TradeSynchronizer,
    interval_seconds: float = 15.0,
) -> None:
    """Run read-only MT5 reconciliation immediately and at a fixed interval."""
    interval = max(10.0, float(interval_seconds))
    while True:
        try:
            await synchronizer.sync_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("MT5 history/position synchronization failed; previous journal state retained.")
        await asyncio.sleep(interval)