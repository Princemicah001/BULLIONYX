"""One-shot, analysis-bypassing XAUUSD MT5 demo entry test.

This module is deliberately separate from the strategy/decision engine. It
proves broker order submission with one minimum-volume demo market order while
retaining account, quote, spread, protective-stop and duplicate-submission gates.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from ..config import Settings
from .broker import MT5Broker
from .journal import TradeJournal
from .types import TradeDirection

ENTRY_TEST_STATE_KEY = "xauusd_demo_entry_test_v1"
ENTRY_TEST_COMMENT = "BX-ENTRY-TEST"
ENTRY_TEST_MAGIC = 20261224
ENTRY_TEST_VOLUME = 0.01


def _direction(value: str | TradeDirection) -> TradeDirection:
    if isinstance(value, TradeDirection):
        selected = value
    else:
        try:
            selected = TradeDirection(str(value).strip().lower())
        except ValueError as exc:
            raise ValueError("direction must be BUY or SELL.") from exc
    if selected not in {TradeDirection.BUY, TradeDirection.SELL}:
        raise ValueError("direction must be BUY or SELL.")
    return selected


def _check_static_safety(settings: Settings, broker: MT5Broker) -> None:
    if settings.broker_type != "mt5_demo":
        raise RuntimeError("Blocked: BROKER_TYPE must be mt5_demo.")
    if settings.allow_live_trading:
        raise RuntimeError("Blocked: ALLOW_LIVE_TRADING must remain false.")
    if not settings.require_human_approval:
        raise RuntimeError("Blocked: REQUIRE_HUMAN_APPROVAL must remain true.")
    if settings.emergency_shutdown:
        raise RuntimeError("Blocked: emergency shutdown is active.")
    if not settings.mt5_server or not str(settings.mt5_server).strip():
        raise RuntimeError("Blocked: MT5_SERVER must identify the intended demo server.")
    if os.getenv("BULLIONYX_ENABLE_DEMO_TRADING", "false").strip().lower() not in {
        "1", "true", "yes", "on"
    }:
        raise RuntimeError("Blocked: set BULLIONYX_ENABLE_DEMO_TRADING=true for this one-shot demo test.")
    if not isinstance(broker, MT5Broker) or not broker.demo_only:
        raise RuntimeError("Blocked: active broker is not MT5 demo-only.")
    if settings.mt5_symbol.upper() != "XAUUSD" or [s.upper() for s in settings.mt5_symbols] != ["XAUUSD"]:
        raise RuntimeError("Blocked: this BULLIONYX build is restricted to XAUUSD only.")


def _validate_distances(stop_loss_distance_usd: float, take_profit_distance_usd: float) -> tuple[float, float]:
    sl_distance = float(stop_loss_distance_usd)
    tp_distance = float(take_profit_distance_usd)
    if not (1.0 <= sl_distance <= 100.0):
        raise ValueError("stop_loss_distance_usd must be between 1 and 100 USD.")
    if not (1.0 <= tp_distance <= 100.0):
        raise ValueError("take_profit_distance_usd must be between 1 and 100 USD.")
    return sl_distance, tp_distance


async def _connect_if_needed(broker: MT5Broker) -> bool:
    was_connected = await broker.is_connected()
    if not was_connected:
        await broker.connect()
    return not was_connected


async def _build_preview(
    broker: MT5Broker,
    settings: Settings,
    direction: TradeDirection,
    volume_lots: float,
    stop_loss_distance_usd: float,
    take_profit_distance_usd: float,
) -> dict[str, Any]:
    _check_static_safety(settings, broker)
    if abs(float(volume_lots) - ENTRY_TEST_VOLUME) > 1e-9:
        raise ValueError("This one-shot feasibility test is fixed at exactly 0.01 lots.")
    sl_distance, tp_distance = _validate_distances(
        stop_loss_distance_usd, take_profit_distance_usd
    )

    account = await broker.get_account()
    expected_server = str(settings.mt5_server).strip()
    actual_server = str(account.server or "").strip()
    if actual_server.casefold() != expected_server.casefold():
        raise RuntimeError(
            f"Blocked: expected demo server {expected_server!r}, received {actual_server!r}."
        )
    if not account.trade_allowed:
        raise RuntimeError("Blocked: MT5 account does not permit trading.")

    terminal = await broker.get_terminal_status()
    if not terminal.get("connected"):
        raise RuntimeError("Blocked: MT5 terminal is disconnected.")
    if not terminal.get("trade_allowed") or terminal.get("tradeapi_disabled", True):
        raise RuntimeError(
            "Blocked: MT5 terminal Algo Trading permission is disabled. "
            "Enable Algo Trading and Allow algorithmic trading in MT5."
        )

    if await broker.get_positions("XAUUSD"):
        raise RuntimeError("Blocked: an XAUUSD position is already open; reconcile it before this isolated test.")
    if await broker.get_orders("XAUUSD"):
        raise RuntimeError("Blocked: an XAUUSD pending order already exists; reconcile it before this test.")

    quote = await broker.get_price("XAUUSD")
    now = datetime.now(timezone.utc)
    quote_time = quote.timestamp
    if quote_time.tzinfo is None:
        quote_time = quote_time.replace(tzinfo=timezone.utc)
    age = (now - quote_time).total_seconds()
    if age < -5:
        raise RuntimeError(f"Blocked: XAUUSD quote timestamp is {-age:.1f}s in the future.")
    if age > float(settings.max_tick_age_seconds):
        raise RuntimeError(f"Blocked: XAUUSD quote is stale ({age:.1f}s old).")

    spec = await broker.get_instrument_spec("XAUUSD")
    if not spec.trade_allowed:
        raise RuntimeError("Blocked: broker reports XAUUSD trading is disabled.")
    if spec.min_lot > ENTRY_TEST_VOLUME or spec.max_lot < ENTRY_TEST_VOLUME:
        raise RuntimeError("Blocked: broker volume limits do not permit 0.01 lots.")
    step = float(spec.lot_step or 0.01)
    steps = ENTRY_TEST_VOLUME / step
    if abs(steps - round(steps)) > 1e-8:
        raise RuntimeError("Blocked: 0.01 lots does not match the broker volume step.")
    if quote.spread_points > float(settings.max_spread_points):
        raise RuntimeError(
            f"Blocked: XAUUSD spread {quote.spread_points:.1f} points exceeds "
            f"the {settings.max_spread_points:.1f}-point execution limit."
        )

    minimum_distance = max(1.0, float(spec.point) * 10.0)
    if sl_distance < minimum_distance or tp_distance < minimum_distance:
        raise RuntimeError(
            f"Protective distances must each be at least {minimum_distance:.2f} USD for XAUUSD."
        )

    entry = quote.ask if direction == TradeDirection.BUY else quote.bid
    if direction == TradeDirection.BUY:
        stop_loss = round(entry - sl_distance, spec.digits)
        take_profit = round(entry + tp_distance, spec.digits)
    else:
        stop_loss = round(entry + sl_distance, spec.digits)
        take_profit = round(entry - tp_distance, spec.digits)

    return {
        "symbol": "XAUUSD",
        "broker_symbol": spec.symbol,
        "direction": direction.value.upper(),
        "volume_lots": ENTRY_TEST_VOLUME,
        "account_server": account.server,
        "account_balance": account.balance,
        "account_equity": account.equity,
        "bid": quote.bid,
        "ask": quote.ask,
        "spread_points": quote.spread_points,
        "quote_timestamp": quote_time.isoformat(),
        "quote_age_seconds": round(age, 3),
        "reference_entry_price": round(entry, spec.digits),
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "stop_loss_distance_usd": sl_distance,
        "take_profit_distance_usd": tp_distance,
        "strategy_analysis_bypassed": True,
        "demo_only": True,
        "live_trading_allowed": False,
    }


async def preview_xauusd_demo_entry(
    broker: MT5Broker,
    settings: Settings,
    direction: str | TradeDirection,
    volume_lots: float = ENTRY_TEST_VOLUME,
    stop_loss_distance_usd: float = 5.0,
    take_profit_distance_usd: float = 5.0,
) -> dict[str, Any]:
    """Read-only preview for the one-shot 0.01-lot XAUUSD demo entry test."""
    selected = _direction(direction)
    connected_here = await _connect_if_needed(broker)
    try:
        return await _build_preview(
            broker, settings, selected, volume_lots,
            stop_loss_distance_usd, take_profit_distance_usd,
        )
    finally:
        if connected_here:
            await broker.disconnect()


async def execute_xauusd_demo_entry_test(
    broker: MT5Broker,
    journal: TradeJournal,
    settings: Settings,
    direction: str | TradeDirection,
    user_confirmed: bool,
    volume_lots: float = ENTRY_TEST_VOLUME,
    stop_loss_distance_usd: float = 5.0,
    take_profit_distance_usd: float = 5.0,
) -> dict[str, Any]:
    """Submit one explicitly confirmed XAUUSD demo market order; never retry automatically."""
    if user_confirmed is not True:
        raise RuntimeError("Execution blocked: explicit confirmation is required.")
    selected = _direction(direction)
    connected_here = await _connect_if_needed(broker)
    try:
        preview = await _build_preview(
            broker, settings, selected, volume_lots,
            stop_loss_distance_usd, take_profit_distance_usd,
        )
        previous = journal.get_state(ENTRY_TEST_STATE_KEY)
        if previous:
            raise RuntimeError(
                "The one-shot XAUUSD entry test has already been attempted. "
                f"Stored result: {previous}. Do not retry; inspect MT5 positions and history."
            )

        latest = await broker.get_price("XAUUSD")
        now = datetime.now(timezone.utc)
        latest_time = latest.timestamp
        if latest_time.tzinfo is None:
            latest_time = latest_time.replace(tzinfo=timezone.utc)
        latest_age = (now - latest_time).total_seconds()
        if latest_age < -5 or latest_age > float(settings.max_tick_age_seconds):
            raise RuntimeError("Execution blocked: final XAUUSD quote is future-dated or stale.")
        if latest.spread_points > float(settings.max_spread_points):
            raise RuntimeError("Execution blocked: XAUUSD spread widened beyond the configured limit.")

        spec = await broker.get_instrument_spec("XAUUSD")
        entry = latest.ask if selected == TradeDirection.BUY else latest.bid
        max_drift = float(settings.max_slippage_points) * float(spec.point)
        if abs(entry - float(preview["reference_entry_price"])) > max_drift:
            raise RuntimeError("Execution blocked: XAUUSD moved beyond the configured slippage allowance.")

        sl_distance, tp_distance = _validate_distances(
            stop_loss_distance_usd, take_profit_distance_usd
        )
        if selected == TradeDirection.BUY:
            stop_loss = round(entry - sl_distance, spec.digits)
            take_profit = round(entry + tp_distance, spec.digits)
        else:
            stop_loss = round(entry + sl_distance, spec.digits)
            take_profit = round(entry - tp_distance, spec.digits)

        attempt = {
            "status": "in_progress",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "symbol": "XAUUSD",
            "direction": selected.value,
            "volume_lots": ENTRY_TEST_VOLUME,
            "account_server": preview["account_server"],
            "reference_entry_price": round(entry, spec.digits),
            "stop_loss": stop_loss,
            "take_profit": take_profit,
        }
        journal.set_state(ENTRY_TEST_STATE_KEY, attempt)

        try:
            order = await broker.place_order(
                symbol="XAUUSD",
                direction=selected,
                volume=ENTRY_TEST_VOLUME,
                stop_loss=stop_loss,
                take_profit=take_profit,
                comment=ENTRY_TEST_COMMENT,
                magic=ENTRY_TEST_MAGIC,
            )
            positions = await broker.get_positions("XAUUSD")
            matching = next(
                (
                    p for p in positions
                    if p.type == selected.value
                    and abs(float(p.volume) - ENTRY_TEST_VOLUME) < 1e-8
                    and ENTRY_TEST_COMMENT in (p.comment or "")
                ),
                None,
            )
            result = {
                "status": "filled" if order.state == "filled" else order.state,
                "symbol": "XAUUSD",
                "direction": selected.value.upper(),
                "volume_lots": order.volume,
                "broker_order_ticket": str(order.ticket),
                "position_ticket": str(matching.ticket) if matching else None,
                "position_verified": matching is not None,
                "entry_price": order.price_open,
                "stop_loss": order.sl,
                "take_profit": order.tp,
                "account_server": preview["account_server"],
                "submitted_at": datetime.now(timezone.utc).isoformat(),
                "analysis_bypassed": True,
                "demo_only": True,
            }
            journal.set_state(
                ENTRY_TEST_STATE_KEY,
                {"status": "attempted", "finished_at": datetime.now(timezone.utc).isoformat(), "result": result},
            )
            return result
        except Exception as exc:
            journal.set_state(
                ENTRY_TEST_STATE_KEY,
                {
                    "status": "outcome_unknown_or_rejected",
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                    "error": f"{type(exc).__name__}: {exc}",
                    "attempt": attempt,
                },
            )
            raise RuntimeError(
                "The one-shot order submission did not return a confirmed fill. "
                "Do not retry: inspect MT5 positions and trade history first. "
                f"Underlying error: {type(exc).__name__}: {exc}"
            ) from exc
    finally:
        if connected_here:
            await broker.disconnect()
