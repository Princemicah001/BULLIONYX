"""Stage 3: Broker connectivity layer.

Provides a broker abstraction with two implementations:

* ``MockBroker`` -- in-memory simulated broker for development, testing and
  forward-testing without a live terminal.  Always safe to use.
* ``MT5Broker`` -- real MetaTrader 5 demo/live connection via ``mt5linux``
  (Linux Wine + RPyC), ``metatraderx`` (Linux), or ``MetaTrader5`` (Windows).

All order routing, price queries, candle retrieval, account reads, deal
history reconciliation and position management go through this layer so the
strategy, risk and execution engines remain broker-agnostic.
"""

from __future__ import annotations

import asyncio
import logging
import math
import multiprocessing as mp
import random
import time
import uuid
import sys
from pathlib import Path
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import get_settings
from .types import (
    BrokerAccount,
    BrokerDeal,
    BrokerOrder,
    BrokerPosition,
    BrokerPrice,
    BrokerType,
    Candle,
    InstrumentSpec,
    TradeDirection,
)

log = logging.getLogger(__name__)


def mt5_server_time_to_utc(raw_timestamp: int | float | None, server_utc_offset_hours: float = 0.0) -> datetime | None:
    """Convert an MT5 broker-server clock timestamp to UTC.

    MT5 broker timestamps can represent the broker's wall clock encoded as an
    epoch-like value. Configure the server's UTC offset explicitly; never infer
    an offset from a single quote because that could hide a real host clock
    error. A server at UTC+2 therefore uses server_utc_offset_hours=2.
    """
    if raw_timestamp is None:
        return None
    offset = float(server_utc_offset_hours)
    if not -14.0 <= offset <= 14.0:
        raise ValueError("MT5 server UTC offset must be between -14 and +14 hours")
    return datetime.fromtimestamp(float(raw_timestamp), tz=timezone.utc) - timedelta(hours=offset)


class BrokerError(RuntimeError):
    """Raised when a broker operation fails."""


class BrokerNotConnected(BrokerError):
    """Raised when an operation requires an active broker connection."""


class BrokerOrderNotExecuted(BrokerError):
    """The broker adapter positively knows that no position was opened."""


def adverse_slippage_points(
    direction: TradeDirection,
    expected_price: float,
    live_price: float,
    point: float,
) -> float:
    """Return adverse-only slippage; favourable price improvement is zero."""
    expected = float(expected_price)
    live = float(live_price)
    price_point = float(point)
    if not all(math.isfinite(value) for value in (expected, live, price_point)) or price_point <= 0:
        raise ValueError("Expected price, live price and instrument point must be finite; point must be positive.")
    adverse_move = (
        live - expected
        if direction == TradeDirection.BUY
        else expected - live
    )
    return round(max(0.0, adverse_move) / price_point, 2)


# Canonical timeframe normalization (supports MT5 and Twelve Data styles)
TIMEFRAME_MINUTES: dict[str, int] = {
    "M1": 1, "1M": 1, "1MIN": 1,
    "M5": 5, "5M": 5, "5MIN": 5,
    "M15": 15, "15M": 15, "15MIN": 15,
    "M30": 30, "30M": 30, "30MIN": 30,
    "H1": 60, "1H": 60, "60MIN": 60,
    "H4": 240, "4H": 240,
    "D1": 1440, "1D": 1440, "1DAY": 1440,
}

# Common broker suffix variants for gold (e.g. Exness Standard/Raw/Zero/Cent)
SYMBOL_VARIANTS: dict[str, tuple[str, ...]] = {
    "XAUUSD": ("XAUUSD", "XAUUSDm", "XAUUSDc", "XAUUSD.a", "XAUUSD.r", "XAUUSDpro", "GOLD"),
    "XAU/USD": ("XAUUSD", "XAUUSDm", "XAUUSDc", "XAUUSD.a", "XAUUSD.r", "XAUUSDpro", "GOLD"),
}


def normalize_volume(volume: float, spec: InstrumentSpec) -> float:
    """Round volume down to the broker's lot_step and clamp to [min_lot, max_lot]."""
    step = spec.lot_step if spec.lot_step > 0 else 0.01
    if volume < spec.min_lot:
        return 0.0
    steps = math.floor((volume + 1e-12) / step)
    rounded = steps * step
    rounded = min(rounded, spec.max_lot)
    decimals = max(0, len(f"{step:.8f}".rstrip("0").split(".")[-1])) if "." in f"{step:.8f}" else 0
    return round(rounded, decimals)


def normalize_price(price: float | None, digits: int) -> float | None:
    if price is None:
        return None
    return round(float(price), max(0, int(digits)))


def timeframe_to_minutes(timeframe: str) -> int:
    key = (timeframe or "M15").strip().upper()
    if key not in TIMEFRAME_MINUTES:
        raise ValueError(f"Unsupported timeframe: {timeframe}")
    return TIMEFRAME_MINUTES[key]


class Broker(ABC):
    """Abstract broker interface."""

    @abstractmethod
    async def connect(self) -> None:
        """Establish a connection to the broker terminal / API."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Close the broker connection."""

    @abstractmethod
    async def is_connected(self) -> bool:
        """Return True if the broker connection is live."""

    @abstractmethod
    async def get_account(self) -> BrokerAccount:
        """Return live account balance, equity, margin and related fields."""

    @abstractmethod
    async def get_price(self, symbol: str) -> BrokerPrice:
        """Return the current executable bid/ask quote for a symbol."""

    @abstractmethod
    async def get_instrument_spec(self, symbol: str) -> InstrumentSpec:
        """Return instrument specification (lot sizes, tick size, etc.)."""

    @abstractmethod
    async def get_positions(self, symbol: str | None = None) -> list[BrokerPosition]:
        """Return open positions, optionally filtered by symbol."""

    @abstractmethod
    async def get_orders(self, symbol: str | None = None) -> list[BrokerOrder]:
        """Return pending orders (NOT filled market orders), optionally filtered by symbol."""

    @abstractmethod
    async def place_order(
        self,
        symbol: str,
        direction: TradeDirection,
        volume: float,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        comment: str = "",
        magic: int | None = None,
        expected_price: float | None = None,
    ) -> BrokerOrder:
        """Submit a market order against a fresh quote and optional expected price."""

    @abstractmethod
    async def close_position(
        self,
        position_ticket: int | str,
        volume: float | None = None,
        comment: str = "",
    ) -> BrokerOrder:
        """Close (fully or partially) an open position."""

    @abstractmethod
    async def modify_position(
        self,
        position_ticket: int | str,
        stop_loss: float | None = None,
        take_profit: float | None = None,
    ) -> BrokerPosition:
        """Update SL/TP on an open position (preserving unspecified field)."""

    @abstractmethod
    async def cancel_order(self, order_ticket: int | str) -> bool:
        """Cancel a pending order. Returns True on success."""

    async def get_candles(
        self, symbol: str, timeframe: str = "M15", count: int = 200, *,
        allow_stale: bool = False,
    ) -> list[Candle]:
        """Return OHLCV candles; stale history is opt-in for chart display only."""
        return []

    async def get_history_deals(
        self,
        start_time: datetime,
        end_time: datetime | None = None,
        symbol: str | None = None,
        position_id: int | str | None = None,
    ) -> list[BrokerDeal]:
        """Return historical deals for a time window or one MT5 position identifier."""
        return []

    async def resolve_symbol(self, symbol: str) -> str:
        """Resolve canonical symbol to broker-specific symbol name."""
        return symbol.replace("/", "")


# ---------------------------------------------------------------------------
# Mock broker -- deterministic simulation / testing mode
# ---------------------------------------------------------------------------


class MockBroker(Broker):
    """In-memory simulated broker with realistic pricing, spread, SL/TP and deals.

    Safe for development, unit tests, and dry-run forward testing.
    """

    def __init__(
        self,
        symbol: str = "XAUUSD",
        base_price: float = 2650.0,
        spread_price: float = 0.20,
        initial_balance: float = 10000.0,
        leverage: int = 100,
        seed: int = 42,
        commission_per_lot: float = 7.0,
    ):
        self.symbol = symbol
        self.base_price = float(base_price)
        self._spread_price = float(spread_price)
        self._connected = False
        self._price = float(base_price)
        self._rng = random.Random(seed)
        self._commission_per_lot = float(commission_per_lot)
        self._balance = float(initial_balance)
        self._leverage = int(leverage) if leverage > 0 else 100
        self._account_login = 12345678
        self._account_server = "Mock-Demo"
        self._connected_at: datetime | None = None
        self._positions: dict[str, BrokerPosition] = {}
        self._pending_orders: dict[str, BrokerOrder] = {}
        self._deals: list[BrokerDeal] = []
        self._next_ticket = 1000000
        self._candles_override: dict[str, list[Candle]] = {}
        self._spec = InstrumentSpec(
            symbol=symbol,
            digits=2,
            point=0.01,
            tick_size=0.01,
            tick_value=1.0,
            contract_size=100.0,
            min_lot=0.01,
            max_lot=500.0,
            lot_step=0.01,
            spread=round(spread_price / 0.01, 2),
            trade_allowed=True,
            source="mock",
            updated_at=datetime.now(timezone.utc),
        )
        self._last_order_id: str | None = None
        self._last_tick_time: datetime = datetime.now(timezone.utc)

    def inject_candles(self, timeframe: str, candles: list[Candle]) -> None:
        """Inject deterministic candles for testing."""
        self._candles_override[timeframe.upper()] = list(candles)
        if candles:
            self._price = candles[-1].close
            self._last_tick_time = candles[-1].timestamp

    def set_price(self, price: float, timestamp: datetime | None = None) -> None:
        """Explicitly move the mock price and evaluate SL/TP triggers."""
        self._price = round(float(price), self._spec.digits)
        self._last_tick_time = timestamp or datetime.now(timezone.utc)
        self._check_sl_tp_triggers()

    def advance_price(self, delta: float | None = None) -> float:
        """Advance mock price by delta (or deterministic small step) and trigger SL/TP."""
        if delta is None:
            delta = self._rng.uniform(-0.8, 0.8)
        self.set_price(self._price + delta)
        return self._price

    def _current_quote(self, symbol: str | None = None) -> BrokerPrice:
        half = self._spread_price / 2.0
        bid = round(self._price - half, self._spec.digits)
        ask = round(self._price + half, self._spec.digits)
        return BrokerPrice(
            symbol=symbol or self.symbol,
            bid=bid,
            ask=ask,
            spread=self._spread_price,
            timestamp=datetime.now(timezone.utc),
            source="mock",
            point=self._spec.point,
        )

    def _check_sl_tp_triggers(self) -> None:
        """Auto-close positions whose SL or TP is hit by the current quote."""
        quote = self._current_quote()
        to_close: list[tuple[str, float, str]] = []
        for key, pos in self._positions.items():
            if pos.type == "buy":
                pos.price_current = quote.bid
                pos.profit = round((quote.bid - pos.price_open) * pos.volume * self._spec.contract_size, 2)
                if pos.sl is not None and quote.bid <= pos.sl:
                    to_close.append((key, pos.sl, "stop_loss"))
                elif pos.tp is not None and quote.bid >= pos.tp:
                    to_close.append((key, pos.tp, "take_profit"))
            else:
                pos.price_current = quote.ask
                pos.profit = round((pos.price_open - quote.ask) * pos.volume * self._spec.contract_size, 2)
                if pos.sl is not None and quote.ask >= pos.sl:
                    to_close.append((key, pos.sl, "stop_loss"))
                elif pos.tp is not None and quote.ask <= pos.tp:
                    to_close.append((key, pos.tp, "take_profit"))
        for key, exit_price, reason in to_close:
            self._finalize_close(key, exit_price, self._positions[key].volume, reason)

    def _finalize_close(self, key: str, close_price: float, close_volume: float, reason: str) -> BrokerOrder:
        pos = self._positions[key]
        pnl = (close_price - pos.price_open) * close_volume * self._spec.contract_size
        if pos.type == "sell":
            pnl = -pnl
        commission = round(close_volume * self._commission_per_lot, 2)
        net_pnl = round(pnl - commission, 2)
        self._balance = round(self._balance + net_pnl, 2)
        now = datetime.now(timezone.utc)
        close_ticket = self._next_ticket
        self._next_ticket += 1
        deal = BrokerDeal(
            ticket=close_ticket,
            order=close_ticket,
            position_id=pos.ticket,
            symbol=pos.symbol,
            type="sell" if pos.type == "buy" else "buy",
            entry="out",
            volume=close_volume,
            price=round(close_price, self._spec.digits),
            profit=round(pnl, 2),
            swap=pos.swap,
            commission=-commission,
            time=now,
            comment=reason,
            reason=reason,
        )
        self._deals.append(deal)
        if close_volume >= pos.volume - 1e-9:
            del self._positions[key]
        else:
            pos.volume = round(pos.volume - close_volume, 2)
            pos.updated_at = now
        return BrokerOrder(
            ticket=close_ticket,
            symbol=pos.symbol,
            type="market_close",
            volume=close_volume,
            price_open=round(close_price, self._spec.digits),
            sl=None,
            tp=None,
            state="filled",
            time_setup=now,
            comment=reason,
        )

    async def connect(self) -> None:
        self._connected = True
        self._connected_at = datetime.now(timezone.utc)
        log.info("MockBroker connected (simulated %s account)", self._account_login)

    async def disconnect(self) -> None:
        self._connected = False

    async def is_connected(self) -> bool:
        return self._connected

    async def get_account(self) -> BrokerAccount:
        if not self._connected:
            raise BrokerNotConnected("MockBroker is not connected")
        unrealized = 0.0
        margin_used = 0.0
        for pos in self._positions.values():
            quote = self._current_quote(pos.symbol)
            if pos.type == "buy":
                cur_price = quote.bid
                pos_pnl = (cur_price - pos.price_open) * pos.volume * self._spec.contract_size
            else:
                cur_price = quote.ask
                pos_pnl = (pos.price_open - cur_price) * pos.volume * self._spec.contract_size
            pos.price_current = cur_price
            pos.profit = round(pos_pnl, 2)
            unrealized += pos_pnl
            margin_used += (pos.volume * self._spec.contract_size * pos.price_open) / float(self._leverage)

        equity = round(self._balance + unrealized, 2)
        margin_used = round(margin_used, 2)
        free_margin = round(equity - margin_used, 2)
        margin_level = round((equity / margin_used) * 100.0, 2) if margin_used > 0 else None
        return BrokerAccount(
            login=self._account_login,
            balance=round(self._balance, 2),
            equity=equity,
            margin=margin_used,
            free_margin=free_margin,
            profit=round(unrealized, 2),
            margin_level=margin_level,
            currency="USD",
            leverage=self._leverage,
            server=self._account_server,
            trade_allowed=True,
            connected_at=self._connected_at,
            updated_at=datetime.now(timezone.utc),
        )

    async def get_price(self, symbol: str) -> BrokerPrice:
        if not self._connected:
            raise BrokerNotConnected("MockBroker is not connected")
        return self._current_quote(symbol)

    async def get_instrument_spec(self, symbol: str) -> InstrumentSpec:
        if not self._connected:
            raise BrokerNotConnected("MockBroker is not connected")
        return InstrumentSpec(
            symbol=symbol,
            digits=self._spec.digits,
            point=self._spec.point,
            tick_size=self._spec.tick_size,
            tick_value=self._spec.tick_value,
            contract_size=self._spec.contract_size,
            min_lot=self._spec.min_lot,
            max_lot=self._spec.max_lot,
            lot_step=self._spec.lot_step,
            spread=round(self._spread_price / self._spec.point, 2),
            swap_long=self._spec.swap_long,
            swap_short=self._spec.swap_short,
            trade_allowed=self._spec.trade_allowed,
            source="mock",
            updated_at=datetime.now(timezone.utc),
        )

    async def get_positions(self, symbol: str | None = None) -> list[BrokerPosition]:
        if not self._connected:
            raise BrokerNotConnected("MockBroker is not connected")
        quote = self._current_quote()
        positions: list[BrokerPosition] = []
        for pos in self._positions.values():
            if symbol and pos.symbol != symbol:
                continue
            if pos.type == "buy":
                pos.price_current = quote.bid
                pos.profit = round((quote.bid - pos.price_open) * pos.volume * self._spec.contract_size, 2)
            else:
                pos.price_current = quote.ask
                pos.profit = round((pos.price_open - quote.ask) * pos.volume * self._spec.contract_size, 2)
            positions.append(pos)
        return positions

    async def get_orders(self, symbol: str | None = None) -> list[BrokerOrder]:
        if not self._connected:
            raise BrokerNotConnected("MockBroker is not connected")
        orders = list(self._pending_orders.values())
        if symbol:
            orders = [o for o in orders if o.symbol == symbol]
        return orders

    async def place_order(
        self,
        symbol: str,
        direction: TradeDirection,
        volume: float,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        comment: str = "",
        magic: int | None = None,
        expected_price: float | None = None,
    ) -> BrokerOrder:
        if not self._connected:
            raise BrokerNotConnected("MockBroker is not connected")
        if direction not in (TradeDirection.BUY, TradeDirection.SELL):
            raise BrokerError(f"Invalid order direction: {direction}")
        norm_vol = normalize_volume(volume, self._spec)
        if norm_vol <= 0:
            raise BrokerError(f"Volume {volume} below minimum lot {self._spec.min_lot}")
        price = self._current_quote(symbol)
        fill_price = price.ask if direction == TradeDirection.BUY else price.bid
        sl = normalize_price(stop_loss, self._spec.digits)
        tp = normalize_price(take_profit, self._spec.digits)

        # Validate SL/TP orientation
        if direction == TradeDirection.BUY:
            if sl is not None and sl >= fill_price:
                raise BrokerError(f"BUY SL ({sl}) must be below entry ({fill_price})")
            if tp is not None and tp <= fill_price:
                raise BrokerError(f"BUY TP ({tp}) must be above entry ({fill_price})")
        else:
            if sl is not None and sl <= fill_price:
                raise BrokerError(f"SELL SL ({sl}) must be above entry ({fill_price})")
            if tp is not None and tp >= fill_price:
                raise BrokerError(f"SELL TP ({tp}) must be below entry ({fill_price})")

        ticket = self._next_ticket
        self._next_ticket += 1
        now = datetime.now(timezone.utc)
        self._last_order_id = str(ticket)
        position = BrokerPosition(
            ticket=ticket,
            symbol=symbol,
            type=direction.value,
            volume=norm_vol,
            price_open=fill_price,
            sl=sl,
            tp=tp,
            price_current=price.bid if direction == TradeDirection.BUY else price.ask,
            profit=0.0,
            swap=0.0,
            comment=comment or f"BULLIONYX {direction.value}",
            magic=magic,
            time=now,
            updated_at=now,
        )
        self._positions[str(ticket)] = position
        self._deals.append(BrokerDeal(
            ticket=ticket,
            order=ticket,
            position_id=ticket,
            symbol=symbol,
            type=direction.value,
            entry="in",
            volume=norm_vol,
            price=fill_price,
            profit=0.0,
            commission=0.0,
            time=now,
            comment=position.comment,
        ))
        order = BrokerOrder(
            ticket=ticket,
            symbol=symbol,
            type=f"market_{direction.value}",
            volume=norm_vol,
            price_open=fill_price,
            sl=sl,
            tp=tp,
            state="filled",
            time_setup=now,
            magic=magic,
            comment=position.comment,
        )
        log.info(
            "MockBroker filled %s %.2f @ %.2f (ticket=%s)",
            direction.value, norm_vol, fill_price, ticket,
        )
        return order

    async def close_position(
        self,
        position_ticket: int | str,
        volume: float | None = None,
        comment: str = "",
    ) -> BrokerOrder:
        if not self._connected:
            raise BrokerNotConnected("MockBroker is not connected")
        key = str(position_ticket)
        if key not in self._positions:
            raise BrokerError(f"Position {position_ticket} not found")
        pos = self._positions[key]
        close_volume = float(volume) if volume is not None else pos.volume
        quote = self._current_quote(pos.symbol)
        close_price = quote.bid if pos.type == "buy" else quote.ask
        order = self._finalize_close(key, close_price, close_volume, comment or "BULLIONYX close")
        log.info("MockBroker closed position %s @ %.2f (ticket=%s)", position_ticket, close_price, order.ticket)
        return order

    async def modify_position(
        self,
        position_ticket: int | str,
        stop_loss: float | None = None,
        take_profit: float | None = None,
    ) -> BrokerPosition:
        if not self._connected:
            raise BrokerNotConnected("MockBroker is not connected")
        key = str(position_ticket)
        if key not in self._positions:
            raise BrokerError(f"Position {position_ticket} not found")
        pos = self._positions[key]
        if stop_loss is not None:
            pos.sl = normalize_price(stop_loss, self._spec.digits)
        if take_profit is not None:
            pos.tp = normalize_price(take_profit, self._spec.digits)
        pos.updated_at = datetime.now(timezone.utc)
        return pos

    async def cancel_order(self, order_ticket: int | str) -> bool:
        if not self._connected:
            raise BrokerNotConnected("MockBroker is not connected")
        key = str(order_ticket)
        if key in self._pending_orders:
            del self._pending_orders[key]
            return True
        return False

    async def get_candles(
        self, symbol: str, timeframe: str = "M15", count: int = 200, *,
        allow_stale: bool = False,
    ) -> list[Candle]:
        if not self._connected:
            raise BrokerNotConnected("MockBroker is not connected")
        tf_key = timeframe.strip().upper()
        if tf_key in self._candles_override:
            return self._candles_override[tf_key][-count:]

        minutes = timeframe_to_minutes(tf_key)
        # Deterministic synthetic OHLCV series ending near self._price
        rng = random.Random(hash((self.symbol, tf_key, round(self.base_price, 1))) & 0xFFFFFFFF)
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        vol_scale = max(0.35, math.sqrt(minutes / 15.0) * 1.4)
        # Build backwards from a clean walk then shift to match current price
        raw_closes: list[float] = [0.0]
        drift = 0.04 * math.sqrt(minutes / 15.0)
        for _ in range(count - 1):
            raw_closes.append(raw_closes[-1] + drift + rng.gauss(0.0, vol_scale))
        offset = self._price - raw_closes[-1]
        candles: list[Candle] = []
        for idx, val in enumerate(raw_closes):
            close = round(val + offset, self._spec.digits)
            if idx == 0:
                open_p = round(close - rng.uniform(-vol_scale, vol_scale), self._spec.digits)
            else:
                open_p = candles[-1].close
            wick_up = abs(rng.gauss(0.0, vol_scale * 0.6))
            wick_dn = abs(rng.gauss(0.0, vol_scale * 0.6))
            high = round(max(open_p, close) + wick_up, self._spec.digits)
            low = round(min(open_p, close) - wick_dn, self._spec.digits)
            ts = now - timedelta(minutes=minutes * (count - 1 - idx))
            candles.append(Candle(
                timestamp=ts,
                open=open_p,
                high=high,
                low=low,
                close=close,
                volume=round(rng.uniform(80.0, 600.0), 1),
            ))
        return candles

    async def get_history_deals(
        self,
        start_time: datetime,
        end_time: datetime | None = None,
        symbol: str | None = None,
        position_id: int | str | None = None,
    ) -> list[BrokerDeal]:
        if not self._connected:
            raise BrokerNotConnected("MockBroker is not connected")
        end = end_time or datetime.now(timezone.utc)
        out = []
        for deal in self._deals:
            if position_id is not None and str(deal.position_id) != str(position_id):
                continue
            if deal.time and (deal.time < start_time or deal.time > end):
                continue
            if symbol and deal.symbol != symbol:
                continue
            out.append(deal)
        return out


def _normalize_mt5linux_position_records(plain: Any, type_tag: str) -> Any:
    """Fill mt5linux's missing TradePosition.position_id from MT5 identifiers.

    Some MetaTrader5 terminal builds expose POSITION_IDENTIFIER as
    "identifier" but omit the extra "position_id" field expected by some
    mt5linux client releases. The client-side materializer otherwise raises
    before BULLIONYX can read the position. Use the stable identifier first,
    and the position ticket only as a compatibility fallback.
    """
    if isinstance(plain, dict):
        normalized = {
            key: _normalize_mt5linux_position_records(value, type_tag)
            for key, value in plain.items()
        }
        if normalized.get(type_tag) == "TradePosition":
            current_id = normalized.get("position_id")
            if current_id in (None, 0, "", "0"):
                fallback_id = normalized.get("identifier")
                if fallback_id in (None, 0, "", "0"):
                    fallback_id = normalized.get("ticket")
                if fallback_id not in (None, 0, "", "0"):
                    normalized["position_id"] = fallback_id
        return normalized
    if isinstance(plain, list):
        return [_normalize_mt5linux_position_records(item, type_tag) for item in plain]
    if isinstance(plain, tuple):
        return tuple(_normalize_mt5linux_position_records(item, type_tag) for item in plain)
    return plain


def _install_mt5linux_position_materializer_compat() -> bool:
    """Patch only the client-side materializer when TradePosition requires position_id."""
    try:
        from mt5linux import _container_manager
        from mt5linux import types as mt5_types
    except Exception as exc:
        raise BrokerError(
            "Could not load mt5linux materialization compatibility layer: "
            f"{type(exc).__name__}: {exc}"
        ) from exc

    type_tag = str(getattr(mt5_types, "MT5_TYPE_TAG", "") or "")
    position_type = getattr(mt5_types, "MT5_TYPES", {}).get("TradePosition")
    required_fields = getattr(position_type, "_fields", ())
    if not type_tag or "position_id" not in required_fields:
        return False

    original_materialize = getattr(_container_manager, "materialize", None)
    if not callable(original_materialize):
        raise BrokerError("Installed mt5linux client has no supported materialize() function.")
    if getattr(original_materialize, "_bullionyx_position_id_compat", False):
        return True

    def materialize_with_position_id_compat(plain):
        normalized = _normalize_mt5linux_position_records(plain, type_tag)
        return original_materialize(normalized)

    materialize_with_position_id_compat._bullionyx_position_id_compat = True
    _container_manager.materialize = materialize_with_position_id_compat
    log.info(
        "Installed mt5linux TradePosition compatibility: missing position_id "
        "will be sourced from identifier, then ticket."
    )
    return True


# ---------------------------------------------------------------------------
# MT5 broker -- real MetaTrader 5 terminal
# ---------------------------------------------------------------------------


class MT5Broker(Broker):
    """Real MetaTrader 5 connection supporting Linux and Windows backends.

    Backends tried in order:
      1. ``mt5linux`` (Linux Wine + RPyC server)
      2. ``metatraderx`` (Linux Wine wrapper)
      3. ``MetaTrader5`` (official Windows package)

    All blocking MT5/RPyC calls execute on a dedicated single-thread executor
    so the asyncio event loop stays responsive and MT5 calls remain serialized.
    """

    def __init__(
        self,
        symbol: str = "XAUUSD",
        login: int | str | None = None,
        password: str | None = None,
        server: str | None = None,
        path: str | None = None,
        mt5linux_host: str = "localhost",
        mt5linux_port: int = 18812,
        demo_only: bool = True,
        deviation_points: int = 10,
        server_utc_offset_hours: float = 0.0,
        request_timeout_seconds: float = 10.0,
        connect_timeout_seconds: float = 30.0,
        heartbeat_timeout_seconds: float = 5.0,
        initialize_timeout_ms: int = 20000,
        process_isolated: bool = False,
    ):
        self.symbol = symbol
        self.login = int(login) if login is not None and str(login).strip().isdigit() else login
        self.password = password
        self.server = server
        self.path = path
        self.mt5linux_host = mt5linux_host
        self.mt5linux_port = int(mt5linux_port)
        self.demo_only = bool(demo_only)
        self.deviation_points = max(1, int(deviation_points))
        self.server_utc_offset_hours = float(server_utc_offset_hours)
        if not -14.0 <= self.server_utc_offset_hours <= 14.0:
            raise ValueError("MT5 server UTC offset must be between -14 and +14 hours")
        self.request_timeout_seconds = max(0.25, float(request_timeout_seconds))
        self.connect_timeout_seconds = max(1.0, float(connect_timeout_seconds))
        self.heartbeat_timeout_seconds = max(0.25, float(heartbeat_timeout_seconds))
        self.initialize_timeout_ms = max(1000, int(initialize_timeout_ms))
        self.process_isolated = bool(process_isolated)
        self._agent_process = None
        self._agent_connection = None
        self._agent_lock = asyncio.Lock()
        self._agent_start_lock = asyncio.Lock()
        self._agent_recovery_lock = asyncio.Lock()
        self._agent_stale_recovery_failures = 0
        self._agent_stale_recovery_retry_after = 0.0
        self._last_agent_stale_restart_monotonic = 0.0
        self._last_local_bridge_restart_monotonic = 0.0
        self._last_local_stack_restart_monotonic = 0.0
        self._agent_config = {
            "symbol": self.symbol, "login": self.login, "password": self.password,
            "server": self.server, "path": self.path,
            "mt5linux_host": self.mt5linux_host, "mt5linux_port": self.mt5linux_port,
            "demo_only": self.demo_only, "deviation_points": self.deviation_points,
            "server_utc_offset_hours": self.server_utc_offset_hours,
            "request_timeout_seconds": self.request_timeout_seconds,
            "connect_timeout_seconds": self.connect_timeout_seconds,
            "heartbeat_timeout_seconds": self.heartbeat_timeout_seconds,
            "initialize_timeout_ms": self.initialize_timeout_ms,
        }
        self._mt5: Any = None
        self._connected = False
        self._spec_cache: dict[str, InstrumentSpec] = {}
        self._symbol_map: dict[str, str] = {}
        self._backend: str | None = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mt5-bridge")
        self._lock = asyncio.Lock()

    async def _run(self, fn, *args, timeout: float | None = None, **kwargs):
        """Run blocking MT5 calls with a bounded await."""
        operation_timeout = max(
            0.25,
            float(timeout) if timeout is not None else self.request_timeout_seconds,
        )
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(self._executor, lambda: fn(*args, **kwargs))
        try:
            return await asyncio.wait_for(future, timeout=operation_timeout + 0.5)
        except asyncio.TimeoutError as exc:
            self._connected = False
            raise BrokerError(f"MT5 operation timed out after {operation_timeout:.1f}s") from exc

    async def _start_agent(self) -> None:
        """Serialize agent startup so concurrent dashboard/runner connects cannot close each other's pipe."""
        async with self._agent_start_lock:
            # Do not replace an agent while an RPC still owns its connection.
            async with self._agent_lock:
                await self._start_agent_locked()

    async def _start_agent_locked(self) -> None:
        if self._agent_process is not None and self._agent_process.is_alive() and self._connected:
            return
        self._terminate_agent()
        context = mp.get_context("spawn")
        parent_conn, child_conn = context.Pipe(duplex=True)
        process = context.Process(
            target=_mt5_agent_worker,
            args=(child_conn, self._agent_config),
            name="bullionyx-mt5-agent",
            daemon=True,
        )
        process.start()
        child_conn.close()
        self._agent_process, self._agent_connection = process, parent_conn
        deadline = time.monotonic() + self.connect_timeout_seconds
        while time.monotonic() < deadline:
            if parent_conn.poll():
                response = parent_conn.recv()
                if not response.get("ok"):
                    error = response.get("error", "unknown startup error")
                    self._terminate_agent()
                    raise BrokerError(f"MT5 agent connection failed: {error}")
                self._backend = response.get("backend")
                self._connected = True
                return
            if not process.is_alive():
                code = process.exitcode
                self._terminate_agent()
                raise BrokerError(f"MT5 agent exited during startup (exit code {code})")
            await asyncio.sleep(0.05)
        self._terminate_agent()
        raise BrokerError(
            f"MT5 agent connection timed out after {self.connect_timeout_seconds:.1f}s; process terminated"
        )

    def _terminate_agent(self) -> None:
        self._connected = False
        connection, process = self._agent_connection, self._agent_process
        self._agent_connection = self._agent_process = None
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass
        if process is not None:
            try:
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=0.5)
                    if process.is_alive() and hasattr(process, "kill"):
                        process.kill()
                        process.join(timeout=0.5)
                else:
                    process.join(timeout=0)
            except Exception as exc:
                log.debug("MT5 agent cleanup warning: %s", exc)

    async def _restart_local_mt5linux_managed_stack(self) -> bool:
        """Last-resort restart of only BULLIONYX-owned terminal/bridge processes.

        This is called only after MT5 itself reports terminal_info.connected=false.
        The bridge manager verifies process-group ownership before signalling;
        an externally managed terminal or server is left untouched.
        """
        host = str(self.mt5linux_host or "").strip().casefold()
        if not self.demo_only or host not in {"localhost", "127.0.0.1", "::1"}:
            return False
        now = time.monotonic()
        if self._last_local_stack_restart_monotonic > 0 and now - self._last_local_stack_restart_monotonic < 300.0:
            return False
        manager = Path(__file__).resolve().parents[2] / "scripts" / "mt5_bridge.py"
        if not manager.is_file():
            return False
        self._last_local_stack_restart_monotonic = now
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(manager),
            "restart-managed",
            cwd=str(manager.parent.parent),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(
                process.communicate(),
                timeout=max(75.0, self.connect_timeout_seconds + 30.0),
            )
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            log.warning("Managed MT5 terminal/bridge restart command timed out")
            return False
        detail = output.decode(errors="replace")[-1500:] if output else ""
        if process.returncode != 0:
            log.warning(
                "Managed MT5 terminal/bridge restart failed (exit=%s): %s",
                process.returncode, detail,
            )
            return False
        log.warning("Restarted manager-owned MT5 terminal/bridge after terminal disconnect: %s", detail.strip())
        return True

    async def _restart_local_mt5linux_bridge_server(self) -> bool:
        """Restart a failed loopback RPyC service without closing MT5 terminal.

        This is a last-resort recovery for a dead/unresponsive local mt5server.exe.
        The manager uses its PID ownership file and refuses to kill externally
        managed Wine processes. It preserves the terminal whenever possible.
        """
        host = str(self.mt5linux_host or "").strip().casefold()
        if not self.demo_only or host not in {"localhost", "127.0.0.1", "::1"}:
            return False
        now = time.monotonic()
        if self._last_local_bridge_restart_monotonic > 0 and now - self._last_local_bridge_restart_monotonic < 60.0:
            return False
        manager = Path(__file__).resolve().parents[2] / "scripts" / "mt5_bridge.py"
        if not manager.is_file():
            return False
        self._last_local_bridge_restart_monotonic = now
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(manager),
            "restart-server",
            cwd=str(manager.parent.parent),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(
                process.communicate(),
                timeout=max(45.0, self.connect_timeout_seconds + 15.0),
            )
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            log.warning("MT5 RPyC service restart command timed out")
            return False
        detail = output.decode(errors="replace")[-1500:] if output else ""
        if process.returncode != 0:
            log.warning(
                "MT5 RPyC service restart failed (exit=%s): %s",
                process.returncode, detail,
            )
            return False
        log.warning("Restarted local MT5 RPyC service while preserving the terminal: %s", detail.strip())
        return True

    async def _restart_agent_for_stale_quote(self, symbol: str) -> bool:
        """Rebuild the isolated MT5 client after a frozen/stale quote.

        A terminal/account heartbeat can remain healthy while its market-data
        subscription stops advancing (for example after laptop sleep or a
        network interruption). Recreating only the supervised Python client
        forces MT5 initialize + symbol selection again without blindly
        restarting the user's Wine terminal. Retries use bounded backoff so a
        legitimately closed market cannot cause a process-restart loop.
        """
        if not self.process_isolated:
            return False
        async with self._agent_recovery_lock:
            now = time.monotonic()
            if now < self._agent_stale_recovery_retry_after:
                return False
            # Several dashboard/scanner tasks may observe the same frozen tick.
            # Recheck under the shared recovery lock so they coalesce into one
            # worker restart instead of repeatedly killing a healthy new worker.
            if (
                self._last_agent_stale_restart_monotonic > 0
                and now - self._last_agent_stale_restart_monotonic < 10.0
            ):
                return False
            async with self._agent_start_lock:
                async with self._agent_lock:
                    self._terminate_agent()
                    try:
                        await self._start_agent_locked()
                    except Exception:
                        self._agent_stale_recovery_failures += 1
                        delay = min(
                            120.0,
                            15.0 * (2 ** min(self._agent_stale_recovery_failures - 1, 3)),
                        )
                        self._agent_stale_recovery_retry_after = time.monotonic() + delay
                        raise
                    self._last_agent_stale_restart_monotonic = time.monotonic()
            log.warning(
                "Restarted supervised MT5 client after stale %s quote; "
                "fresh quote validation will determine whether recovery succeeded.",
                symbol,
            )
            return True

    def _mark_stale_quote_recovery_failed(self) -> None:
        self._agent_stale_recovery_failures += 1
        delay = min(
            120.0,
            15.0 * (2 ** min(self._agent_stale_recovery_failures - 1, 3)),
        )
        self._agent_stale_recovery_retry_after = time.monotonic() + delay

    def _mark_stale_quote_recovery_succeeded(self) -> None:
        self._agent_stale_recovery_failures = 0
        self._agent_stale_recovery_retry_after = 0.0

    async def _agent_call(self, method: str, *args, timeout: float | None = None, **kwargs):
        async with self._agent_lock:
            connection, process = self._agent_connection, self._agent_process
            if connection is None or process is None or not process.is_alive():
                self._connected = False
                raise BrokerNotConnected("Supervised MT5 agent is not running")
            try:
                connection.send({"method": method, "args": args, "kwargs": kwargs})
            except Exception as exc:
                self._terminate_agent()
                raise BrokerNotConnected(f"Could not send request to MT5 agent: {exc}") from exc

            wait_seconds = float(timeout) if timeout is not None else self.request_timeout_seconds + 1.0
            deadline = time.monotonic() + wait_seconds
            while time.monotonic() < deadline:
                try:
                    if connection.poll():
                        response = connection.recv()
                        if response.get("ok"):
                            return response.get("result")
                        error_text = str(response.get("error", "unknown error"))
                        if response.get("error_type") == "BrokerOrderNotExecuted":
                            raise BrokerOrderNotExecuted(
                                f"MT5 agent {method} confirmed no order was executed: {error_text}"
                            )
                        if "timed out" in error_text.lower() or "timeout" in error_text.lower():
                            # A timed-out operation may have left the worker's
                            # single MT5 thread occupied. Kill it rather than
                            # allowing later requests to queue behind it.
                            self._terminate_agent()
                        raise BrokerError(f"MT5 agent {method} failed: {error_text}")
                except (EOFError, OSError) as exc:
                    self._terminate_agent()
                    raise BrokerNotConnected(f"MT5 agent connection lost: {exc}") from exc
                if not process.is_alive():
                    code = process.exitcode
                    self._terminate_agent()
                    raise BrokerNotConnected(f"MT5 agent exited unexpectedly (exit code {code})")
                await asyncio.sleep(0.025)

            self._terminate_agent()
            raise BrokerError(
                f"MT5 agent operation {method} timed out after {wait_seconds:.1f}s; process terminated"
            )

    def _select_filling_mode(self, mt5: Any, symbol_info: Any) -> int:
        """Choose a filling mode supported by the broker for this symbol."""
        mode_mask = int(getattr(symbol_info, "filling_mode", 0) or 0)
        fok = getattr(mt5, "ORDER_FILLING_FOK", 0)
        ioc = getattr(mt5, "ORDER_FILLING_IOC", 1)
        ret = getattr(mt5, "ORDER_FILLING_RETURN", 2)
        # Bit flags per MT5 docs: 1 = SYMBOL_FILLING_FOK, 2 = SYMBOL_FILLING_IOC
        if mode_mask & 2:
            return ioc
        if mode_mask & 1:
            return fok
        return ret

    def _resolve_symbol_sync(self, symbol: str) -> str:
        mt5 = self._mt5
        clean = symbol.replace("/", "")
        if clean in self._symbol_map:
            return self._symbol_map[clean]

        candidates = list(SYMBOL_VARIANTS.get(symbol, ())) + list(SYMBOL_VARIANTS.get(clean, ()))
        if clean not in candidates:
            candidates.insert(0, clean)
        for suffix in ("m", "c", ".a", ".r", "pro", "_"):
            suffixed = f"{clean}{suffix}"
            if suffixed not in candidates:
                candidates.append(suffixed)

        for cand in dict.fromkeys(candidates):
            info = mt5.symbol_info(cand)
            if info is not None:
                mt5.symbol_select(cand, True)
                self._symbol_map[clean] = cand
                return cand

        # Fallback: search broker symbols matching base symbol
        all_syms = mt5.symbols_get() or []
        clean_upper = clean.upper()
        for sym in all_syms:
            name = getattr(sym, "name", "")
            upper = name.upper()
            if upper.startswith(clean_upper) or ("XAU" in upper and "USD" in upper and "XAU" in clean_upper):
                mt5.symbol_select(name, True)
                self._symbol_map[clean] = name
                return name

        # Default to clean symbol and try selecting it
        mt5.symbol_select(clean, True)
        self._symbol_map[clean] = clean
        return clean

    def _timeframe_constant(self, mt5: Any, timeframe: str) -> int:
        key = timeframe.strip().upper()
        mapping = {
            "M1": "TIMEFRAME_M1", "1M": "TIMEFRAME_M1", "1MIN": "TIMEFRAME_M1",
            "M5": "TIMEFRAME_M5", "5M": "TIMEFRAME_M5", "5MIN": "TIMEFRAME_M5",
            "M15": "TIMEFRAME_M15", "15M": "TIMEFRAME_M15", "15MIN": "TIMEFRAME_M15",
            "M30": "TIMEFRAME_M30", "30M": "TIMEFRAME_M30", "30MIN": "TIMEFRAME_M30",
            "H1": "TIMEFRAME_H1", "1H": "TIMEFRAME_H1", "60MIN": "TIMEFRAME_H1",
            "H4": "TIMEFRAME_H4", "4H": "TIMEFRAME_H4",
            "D1": "TIMEFRAME_D1", "1D": "TIMEFRAME_D1", "1DAY": "TIMEFRAME_D1",
        }
        attr = mapping.get(key)
        if not attr or not hasattr(mt5, attr):
            raise BrokerError(f"Unsupported MT5 timeframe: {timeframe}")
        return int(getattr(mt5, attr))

    def _set_rpyc_request_timeout(self, mt5: Any) -> None:
        """Set a finite RPyC transport deadline for mt5linux."""
        candidates = [getattr(mt5, "_MetaTrader5__conn", None), getattr(mt5, "_conn", None), getattr(mt5, "conn", None)]
        try:
            candidates.extend(vars(mt5).values())
        except Exception:
            pass
        for candidate in candidates:
            config = getattr(candidate, "_config", None)
            if isinstance(config, dict):
                # MT5 initialize() has its own millisecond timeout. Keep
                # RPyC alive long enough for that native timeout to return;
                # the parent process imposes the shorter deadline on normal
                # runtime requests and kills a wedged agent.
                config["sync_request_timeout"] = max(
                    self.request_timeout_seconds,
                    self.connect_timeout_seconds + 5.0,
                )
                return
        log.warning("Could not locate mt5linux RPyC config; Python watchdog remains active")

    def _connect_sync(self) -> tuple[Any, str]:
        mt5 = None
        backend = ""
        errors: list[str] = []

        # 1. mt5linux (Wine + RPyC bridge on Linux)
        try:
            from mt5linux import MetaTrader5 as MT5Linux  # type: ignore
            _install_mt5linux_position_materializer_compat()
            mt5 = MT5Linux(host=self.mt5linux_host, port=self.mt5linux_port,
                           timeout=max(1, int(self.connect_timeout_seconds)), autostart=False)
            self._set_rpyc_request_timeout(mt5)
            backend = "mt5linux"
        except Exception as exc:
            errors.append(f"mt5linux: {exc}")

        # 2. metatraderx
        if mt5 is None:
            try:
                import metatraderx as MT5X  # type: ignore
                mt5 = MT5X
                backend = "metatraderx"
            except Exception as exc:
                errors.append(f"metatraderx: {exc}")

        # 3. Official MetaTrader5 (Windows)
        if mt5 is None:
            try:
                import MetaTrader5 as MT5Official  # type: ignore
                mt5 = MT5Official
                backend = "official"
            except Exception as exc:
                errors.append(f"MetaTrader5: {exc}")

        if mt5 is None:
            raise BrokerError(
                "No MT5 Python backend available (" + "; ".join(errors) + "). "
                "Install mt5linux (Linux + Wine/RPyC bridge), metatraderx, or MetaTrader5 (Windows)."
            )

        init_kwargs: dict[str, Any] = {}
        if backend == "official" and self.path:
            init_kwargs["path"] = self.path
        if self.login is not None:
            init_kwargs["login"] = int(self.login) if isinstance(self.login, (int, str)) and str(self.login).isdigit() else self.login
        if self.password is not None:
            init_kwargs["password"] = str(self.password)
        if self.server is not None:
            init_kwargs["server"] = str(self.server)
        # Bound MetaTrader's native IPC handshake rather than waiting for its
        # much longer default. This lets a dead/unready terminal fail cleanly.
        init_kwargs["timeout"] = self.initialize_timeout_ms

        ok = mt5.initialize(**init_kwargs)
        if not ok:
            last_err = mt5.last_error() if hasattr(mt5, "last_error") else "unknown"
            raise BrokerError(f"MT5 ({backend}) initialize failed: {last_err}")

        # Demo mode must be positively verified. Unknown account modes fail closed.
        info = mt5.account_info()
        if info is None:
            mt5.shutdown()
            raise BrokerError(f"MT5 ({backend}) connected but account_info() returned None")

        if self.demo_only:
            expected_server = str(self.server or "").strip()
            actual_server = str(getattr(info, "server", "") or "").strip()
            if not expected_server:
                mt5.shutdown()
                raise BrokerError(
                    "SAFETY BLOCK: MT5_SERVER must be explicitly configured to the intended "
                    "Exness demo server; refusing to inherit the terminal's previous account."
                )
            if actual_server.casefold() != expected_server.casefold():
                mt5.shutdown()
                raise BrokerError(
                    f"SAFETY BLOCK: MT5 account server mismatch. Expected {expected_server!r}, "
                    f"received {actual_server!r}. Refusing to continue."
                )

            demo_mode = getattr(mt5, "ACCOUNT_TRADE_MODE_DEMO", None)
            trade_mode = getattr(info, "trade_mode", None)
            try:
                verified_demo = (
                    demo_mode is not None and trade_mode is not None
                    and int(trade_mode) == int(demo_mode)
                )
            except (TypeError, ValueError):
                verified_demo = False
            if not verified_demo:
                mt5.shutdown()
                reason = (
                    "account trade mode could not be verified"
                    if trade_mode is None or demo_mode is None
                    else f"account trade mode {trade_mode} is not DEMO ({demo_mode})"
                )
                raise BrokerError(
                    f"SAFETY BLOCK: Connected MT5 account (login={info.login}, "
                    f"server={info.server}) is not verified as a demo account: {reason}. "
                    "Refusing to continue."
                )
        return mt5, backend

    async def connect(self) -> None:
        if self.process_isolated:
            try:
                await self._start_agent()
            except Exception as initial_error:
                # If the local RPyC server itself died, rebuilding only its
                # Python client cannot work. Restart the manager-owned server
                # once, keep the terminal running, then retry agent startup.
                try:
                    bridge_restarted = await self._restart_local_mt5linux_bridge_server()
                except Exception as bridge_error:
                    log.warning("Local MT5 bridge auto-recovery failed: %s", bridge_error)
                    bridge_restarted = False
                if not bridge_restarted:
                    raise
                try:
                    await self._start_agent()
                except Exception as retry_error:
                    raise BrokerError(
                        "MT5 agent startup failed before and after restarting the local RPyC service: "
                        f"initial={type(initial_error).__name__}: {initial_error}; "
                        f"retry={type(retry_error).__name__}: {retry_error}"
                    ) from retry_error
            return
        async with self._lock:
            if self._connected and self._mt5 is not None:
                return
            mt5, backend = await self._run(
                self._connect_sync,
                timeout=max(1.0, self.connect_timeout_seconds - 3.0),
            )
            self._mt5 = mt5
            self._backend = backend
            self._connected = True
            # Ensure default trading symbol is selected in Market Watch
            try:
                resolved = await self._run(self._resolve_symbol_sync, self.symbol)
                log.info(
                    "MT5 broker connected: login=%s server=%s backend=%s symbol=%s",
                    self.login, self.server, self._backend, resolved,
                )
            except Exception as exc:
                log.warning("Connected to MT5 but failed selecting symbol %s: %s", self.symbol, exc)

    async def disconnect(self) -> None:
        if self.process_isolated:
            # Serialize shutdown with startup/reconnect. Drain the active RPC
            # before closing the pipe so a concurrent connect cannot inherit a
            # half-closed multiprocessing Connection handle.
            async with self._agent_start_lock:
                try:
                    if self._agent_process is not None and self._agent_process.is_alive():
                        await self._agent_call("__shutdown__", timeout=2.0)
                except Exception:
                    pass
                finally:
                    async with self._agent_lock:
                        self._terminate_agent()
                        self._connected = False
            return
        async with self._lock:
            if self._mt5 is not None and self._connected:
                try:
                    await self._run(self._mt5.shutdown)
                except Exception as exc:
                    log.debug("MT5 shutdown warning: %s", exc)
            self._connected = False
            self._mt5 = None

    async def is_connected(self) -> bool:
        if self.process_isolated:
            if not self._connected or self._agent_process is None:
                return False
            try:
                healthy = bool(await self._agent_call("is_connected", timeout=self.heartbeat_timeout_seconds))
                if not healthy:
                    self._connected = False
                return healthy
            except Exception:
                self._connected = False
                return False
        if not self._connected or self._mt5 is None:
            return False
        try:
            terminal = await self._run(self._mt5.terminal_info)
            account = await self._run(self._mt5.account_info)
            if terminal is None or account is None or getattr(terminal, "connected", True) is False:
                self._connected = False
                return False
            return True
        except Exception as exc:
            self._connected = False
            log.warning("MT5 heartbeat failed: %s", exc)
            return False

    async def resolve_symbol(self, symbol: str) -> str:
        if self.process_isolated: return await self._agent_call("resolve_symbol", symbol)
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")
        return await self._run(self._resolve_symbol_sync, symbol)

    async def get_account(self) -> BrokerAccount:
        if self.process_isolated: return await self._agent_call("get_account")
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")
        info = await self._run(self._mt5.account_info)
        if info is None:
            raise BrokerError("MT5 account_info() returned None")
        return BrokerAccount(
            login=info.login,
            balance=float(info.balance),
            equity=float(info.equity),
            margin=float(info.margin),
            free_margin=float(info.margin_free),
            profit=float(getattr(info, "profit", 0.0) or 0.0),
            margin_level=float(info.margin_level) if getattr(info, "margin_level", 0) else None,
            currency=str(info.currency),
            leverage=int(info.leverage) if getattr(info, "leverage", 0) else None,
            server=str(info.server),
            trade_allowed=bool(getattr(info, "trade_allowed", True)),
            connected_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

    async def get_instrument_spec(self, symbol: str) -> InstrumentSpec:
        if self.process_isolated: return await self._agent_call("get_instrument_spec", symbol)
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")

        def _fetch():
            resolved = self._resolve_symbol_sync(symbol)
            info = self._mt5.symbol_info(resolved)
            if info is None:
                raise BrokerError(f"MT5 symbol_info({resolved}) returned None")
            point = float(getattr(info, "point", 0.01) or 0.01)
            tick = self._mt5.symbol_info_tick(resolved)
            spread_pts = ((float(tick.ask) - float(tick.bid)) / point) if tick and point > 0 else float(getattr(info, "spread", 0))
            full_mode = getattr(self._mt5, "SYMBOL_TRADE_MODE_FULL", 4)
            spec = InstrumentSpec(
                symbol=resolved,
                digits=int(getattr(info, "digits", 2)),
                point=point,
                tick_size=float(getattr(info, "trade_tick_size", point) or point),
                tick_value=float(getattr(info, "trade_tick_value", 1.0) or 1.0),
                contract_size=float(getattr(info, "trade_contract_size", 100.0) or 100.0),
                min_lot=float(getattr(info, "volume_min", 0.01) or 0.01),
                max_lot=float(getattr(info, "volume_max", 500.0) or 500.0),
                lot_step=float(getattr(info, "volume_step", 0.01) or 0.01),
                spread=round(spread_pts, 2),
                swap_long=float(getattr(info, "swap_long", 0.0) or 0.0),
                swap_short=float(getattr(info, "swap_short", 0.0) or 0.0),
                margin_currency=str(getattr(info, "currency_margin", "USD") or "USD"),
                trade_allowed=bool(getattr(info, "trade_mode", full_mode) == full_mode),
                source="mt5",
                updated_at=datetime.now(timezone.utc),
            )
            self._spec_cache[resolved] = spec
            return spec

        return await self._run(_fetch)

    async def get_price(self, symbol: str) -> BrokerPrice:
        if self.process_isolated:
            # Recover a killed worker before the next quote request. This path
            # is also used by dashboard/WebSocket readers that do not pass
            # through the runner's connection loop.
            if not self._connected or self._agent_process is None or not self._agent_process.is_alive():
                await self.connect()
            try:
                price = await self._agent_call("get_price", symbol)
            except BrokerNotConnected:
                # The RPC pipe was lost or its worker exited. _agent_call has
                # already invalidated the dead worker; start a verified client
                # and retry the same read once.
                await self.connect()
                price = await self._agent_call("get_price", symbol)
            except BrokerError as exc:
                message = str(exc).casefold()
                if "quote is stale" in message or "tick is stale" in message:
                    restarted = await self._restart_agent_for_stale_quote(symbol)
                    if not restarted:
                        # Recovery is in cooldown (for example, the market is
                        # still closed). Preserve the original fail-closed stale
                        # quote rather than restarting or extending backoff on
                        # every dashboard poll.
                        raise
                    try:
                        # One immediate retry proves whether rebuilding the
                        # isolated client restored the market-data subscription.
                        price = await self._agent_call("get_price", symbol)
                    except BrokerError as retry_error:
                        retry_message = str(retry_error).casefold()
                        if "quote is stale" in retry_message or "tick is stale" in retry_message:
                            # If a fresh client still sees the frozen quote,
                            # restart the manager-owned local RPyC service once
                            # (when available), then rebuild the worker again.
                            # The bridge manager has its own 60s throttle; the
                            # quote-recovery path adds exponential backoff.
                            try:
                                bridge_restarted = await self._restart_local_mt5linux_bridge_server()
                                if bridge_restarted:
                                    agent_restarted = await self._restart_agent_for_stale_quote(symbol)
                                    if not agent_restarted:
                                        raise retry_error
                                    try:
                                        price = await self._agent_call("get_price", symbol)
                                    except BrokerError as service_retry_error:
                                        service_message = str(service_retry_error).casefold()
                                        if "quote is stale" not in service_message and "tick is stale" not in service_message:
                                            raise
                                        # Only restart the terminal if MT5 itself
                                        # reports that its broker connection is down.
                                        terminal_status = await self._agent_call("get_terminal_status")
                                        if bool((terminal_status or {}).get("connected")):
                                            raise service_retry_error
                                        stack_restarted = await self._restart_local_mt5linux_managed_stack()
                                        if not stack_restarted:
                                            raise service_retry_error
                                        terminal_agent_restarted = await self._restart_agent_for_stale_quote(symbol)
                                        if not terminal_agent_restarted:
                                            raise service_retry_error
                                        price = await self._agent_call("get_price", symbol)
                                else:
                                    # The terminal status can still reveal a lost
                                    # broker session even when the bridge process is
                                    # externally managed and cannot be restarted here.
                                    terminal_status = await self._agent_call("get_terminal_status")
                                    if bool((terminal_status or {}).get("connected")):
                                        raise retry_error
                                    stack_restarted = await self._restart_local_mt5linux_managed_stack()
                                    if not stack_restarted:
                                        raise retry_error
                                    terminal_agent_restarted = await self._restart_agent_for_stale_quote(symbol)
                                    if not terminal_agent_restarted:
                                        raise retry_error
                                    price = await self._agent_call("get_price", symbol)
                            except BrokerError:
                                self._mark_stale_quote_recovery_failed()
                                raise
                            except Exception as bridge_error:
                                self._mark_stale_quote_recovery_failed()
                                log.warning("Second-stage MT5 bridge recovery failed: %s", bridge_error)
                                raise retry_error
                        else:
                            self._mark_stale_quote_recovery_failed()
                            raise
                elif "timed out" in message or "timeout" in message:
                    # The worker may be alive but its RPyC/terminal call is
                    # wedged. _agent_call terminates it on timeout.
                    await self.connect()
                    price = await self._agent_call("get_price", symbol)
                else:
                    raise
            if not isinstance(price, BrokerPrice):
                raise BrokerError("MT5 agent returned an invalid XAUUSD quote payload")
            age = (datetime.now(timezone.utc) - price.timestamp).total_seconds()
            max_age = float(get_settings().max_tick_age_seconds)
            if age < -5.0:
                raise BrokerError(f"MT5 quote timestamp is {-age:.1f}s in the future")
            if age > max_age:
                # The worker validates as well; retain a parent-side invariant
                # in case an older or alternate worker returns unchecked data.
                self._mark_stale_quote_recovery_failed()
                raise BrokerError(f"MT5 quote is stale ({age:.1f}s old; maximum {max_age:.1f}s)")
            self._mark_stale_quote_recovery_succeeded()
            return price
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")

        def _fetch():
            resolved = self._resolve_symbol_sync(symbol)
            info = self._mt5.symbol_info(resolved)
            point = float(getattr(info, "point", 0.01) or 0.01) if info else 0.01
            tick = self._mt5.symbol_info_tick(resolved)
            if tick is None:
                raise BrokerError(f"MT5 symbol_info_tick({resolved}) returned None")
            bid = float(tick.bid)
            ask = float(tick.ask)
            spread_price = max(0.0, ask - bid)
            raw_time = getattr(tick, "time", None)
            if raw_time is None or float(raw_time) <= 0:
                raise BrokerError(f"MT5 tick for {resolved} did not include a valid broker timestamp")
            ts = mt5_server_time_to_utc(raw_time, self.server_utc_offset_hours)
            if ts is None:
                raise BrokerError(f"MT5 tick for {resolved} could not be timestamp-normalized")
            return BrokerPrice(
                symbol=resolved,
                bid=bid,
                ask=ask,
                spread=round(spread_price, 6),
                timestamp=ts,
                source="mt5",
                point=point,
            )

        price = await self._run(_fetch)
        values = (price.bid, price.ask, price.spread_price)
        if not all(math.isfinite(value) for value in values):
            raise BrokerError("MT5 returned non-finite quote values")
        if price.bid <= 0 or price.ask < price.bid:
            raise BrokerError(f"MT5 returned invalid bid/ask for {price.symbol}: {price.bid}/{price.ask}")
        age = (datetime.now(timezone.utc) - price.timestamp).total_seconds()
        max_age = float(get_settings().max_tick_age_seconds)
        if age < -5:
            raise BrokerError(f"MT5 quote timestamp is {-age:.1f}s in the future")
        if age > max_age:
            raise BrokerError(f"MT5 quote is stale ({age:.1f}s old; maximum {max_age:.1f}s)")
        return price

    async def get_terminal_status(self) -> dict[str, Any]:
        """Return MT5 terminal permissions; fail closed when unavailable."""
        if self.process_isolated:
            return await self._agent_call("get_terminal_status")
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")

        def _fetch():
            info = self._mt5.terminal_info()
            if info is None:
                raise BrokerError("MT5 terminal_info() returned None")
            return {
                "connected": bool(getattr(info, "connected", False)),
                "trade_allowed": bool(getattr(info, "trade_allowed", False)),
                "tradeapi_disabled": bool(getattr(info, "tradeapi_disabled", True)),
                "name": str(getattr(info, "name", "") or ""),
                "company": str(getattr(info, "company", "") or ""),
                "build": int(getattr(info, "build", 0) or 0),
            }

        return await self._run(_fetch)

    async def get_positions(self, symbol: str | None = None) -> list[BrokerPosition]:
        if self.process_isolated: return await self._agent_call("get_positions", symbol)
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")

        def _fetch():
            if symbol:
                resolved = self._resolve_symbol_sync(symbol)
                positions = self._mt5.positions_get(symbol=resolved)
            else:
                positions = self._mt5.positions_get()
            if positions is None:
                try:
                    error = self._mt5.last_error()
                except Exception:
                    error = "unavailable"
                raise BrokerError(f"MT5 positions_get() failed: {error}")
            if len(positions) == 0:
                return []
            out: list[BrokerPosition] = []
            for pos in positions:
                out.append(BrokerPosition(
                    ticket=pos.ticket,
                    symbol=str(pos.symbol),
                    type="buy" if pos.type == self._mt5.ORDER_TYPE_BUY else "sell",
                    volume=float(pos.volume),
                    price_open=float(pos.price_open),
                    sl=float(pos.sl) if pos.sl else None,
                    tp=float(pos.tp) if pos.tp else None,
                    price_current=float(pos.price_current),
                    profit=float(pos.profit),
                    swap=float(pos.swap),
                    comment=str(pos.comment),
                    magic=int(pos.magic) if pos.magic else None,
                    time=mt5_server_time_to_utc(getattr(pos, "time", None), self.server_utc_offset_hours),
                    updated_at=datetime.now(timezone.utc),
                    position_id=str(getattr(pos, "identifier", None) or pos.ticket),
                ))
            return out

        return await self._run(_fetch)

    async def get_orders(self, symbol: str | None = None) -> list[BrokerOrder]:
        if self.process_isolated: return await self._agent_call("get_orders", symbol)
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")

        def _fetch():
            if symbol:
                resolved = self._resolve_symbol_sync(symbol)
                orders = self._mt5.orders_get(symbol=resolved)
            else:
                orders = self._mt5.orders_get()
            if orders is None:
                try:
                    error = self._mt5.last_error()
                except Exception:
                    error = "unavailable"
                raise BrokerError(f"MT5 orders_get() failed: {error}")
            if len(orders) == 0:
                return []
            out: list[BrokerOrder] = []
            for order in orders:
                out.append(BrokerOrder(
                    ticket=order.ticket,
                    symbol=str(order.symbol),
                    type=str(order.type),
                    volume=float(order.volume_initial),
                    price_open=float(order.price_open),
                    sl=float(order.sl) if order.sl else None,
                    tp=float(order.tp) if order.tp else None,
                    state=str(order.state),
                    time_setup=mt5_server_time_to_utc(getattr(order, "time_setup", None), self.server_utc_offset_hours),
                    magic=int(order.magic) if order.magic else None,
                    comment=str(order.comment),
                ))
            return out

        return await self._run(_fetch)

    async def place_order(
        self,
        symbol: str,
        direction: TradeDirection,
        volume: float,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        comment: str = "",
        magic: int | None = None,
        expected_price: float | None = None,
    ) -> BrokerOrder:
        if self.process_isolated:
            return await self._agent_call(
                "place_order", symbol, direction, volume, stop_loss, take_profit,
                comment, magic, expected_price=expected_price,
            )
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")
        if direction not in (TradeDirection.BUY, TradeDirection.SELL):
            raise BrokerError(f"Invalid order direction: {direction}")

        def _send():
            mt5 = self._mt5
            resolved = self._resolve_symbol_sync(symbol)
            info = mt5.symbol_info(resolved)
            if info is None:
                raise BrokerOrderNotExecuted(f"MT5 symbol_info({resolved}) returned None; order_send was not called.")
            digits = int(getattr(info, "digits", 2))
            point = float(getattr(info, "point", 0.01) or 0.01)
            spec = InstrumentSpec(
                symbol=resolved,
                digits=digits,
                point=point,
                lot_step=float(getattr(info, "volume_step", 0.01) or 0.01),
                min_lot=float(getattr(info, "volume_min", 0.01) or 0.01),
                max_lot=float(getattr(info, "volume_max", 500.0) or 500.0),
            )
            norm_vol = normalize_volume(volume, spec)
            if norm_vol <= 0:
                raise BrokerOrderNotExecuted(f"Volume {volume} below minimum lot {spec.min_lot}; order_send was not called.")

            order_type = mt5.ORDER_TYPE_BUY if direction == TradeDirection.BUY else mt5.ORDER_TYPE_SELL
            filling_mode = self._select_filling_mode(mt5, info)
            retcode_done = getattr(mt5, "TRADE_RETCODE_DONE", 10009)
            retcode_done_partial = getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010)
            retcode_requote = getattr(mt5, "TRADE_RETCODE_REQUOTE", 10004)
            retcode_price_changed = getattr(mt5, "TRADE_RETCODE_PRICE_CHANGED", 10020)
            retcode_client_disabled = getattr(mt5, "TRADE_RETCODE_CLIENT_DISABLES_AT", 10027)
            settings = get_settings()
            max_tick_age = max(
                0.5,
                min(
                    float(getattr(settings, "mt5_order_tick_max_age_seconds", 3.0)),
                    float(settings.max_tick_age_seconds),
                ),
            )

            last_result = None
            for attempt in range(2):
                # Check terminal Algo Trading permissions immediately before
                # obtaining the quote and submitting this market request.
                terminal = mt5.terminal_info()
                if terminal is None:
                    raise BrokerOrderNotExecuted("MT5 terminal_info() returned None before order_send.")
                if not bool(getattr(terminal, "connected", False)):
                    raise BrokerOrderNotExecuted("MT5 terminal is disconnected; order_send blocked.")
                if not bool(getattr(terminal, "trade_allowed", False)) or bool(
                    getattr(terminal, "tradeapi_disabled", True)
                ):
                    raise BrokerOrderNotExecuted(
                        "MT5 Algo Trading is disabled (terminal_info.trade_allowed=false "
                        "or tradeapi_disabled=true). Enable Algo Trading in the MT5 terminal "
                        "before attempting an order. No order was sent."
                    )

                tick = mt5.symbol_info_tick(resolved)
                if tick is None:
                    raise BrokerOrderNotExecuted(f"MT5 symbol_info_tick({resolved}) returned None; order_send was not called.")

                raw_tick_time = getattr(tick, "time_msc", None)
                if raw_tick_time and float(raw_tick_time) > 0:
                    tick_time = mt5_server_time_to_utc(
                        float(raw_tick_time) / 1000.0, self.server_utc_offset_hours
                    )
                else:
                    raw_tick_time = getattr(tick, "time", None)
                    tick_time = mt5_server_time_to_utc(
                        raw_tick_time, self.server_utc_offset_hours
                    ) if raw_tick_time is not None else None
                if tick_time is None:
                    raise BrokerOrderNotExecuted(f"MT5 {resolved} tick has no valid broker timestamp; order_send was not called.")
                tick_age = (datetime.now(timezone.utc) - tick_time).total_seconds()
                if tick_age < -5.0:
                    raise BrokerOrderNotExecuted(
                        f"MT5 {resolved} tick timestamp is {-tick_age:.2f}s in the future; order_send blocked."
                    )
                if tick_age > max_tick_age:
                    raise BrokerOrderNotExecuted(
                        f"MT5 {resolved} tick is stale ({tick_age:.2f}s old; "
                        f"maximum order tick age {max_tick_age:.2f}s); order_send blocked."
                    )

                live_bid = float(tick.bid)
                live_ask = float(tick.ask)
                spread_price = max(0.0, live_ask - live_bid)
                spread_points = spread_price / point if point > 0 else float("inf")
                # Re-check the spread on the exact quote used for order_send;
                # the earlier strategy/risk quote may have gone stale meanwhile.
                scalp_order = str(comment or "").upper().startswith("BYX-SC-")
                spread_limit = float(
                    getattr(settings, "max_scalp_spread_points", settings.max_spread_points)
                    if scalp_order else settings.max_spread_points
                )
                if spread_limit > 0 and spread_points > spread_limit:
                    raise BrokerOrderNotExecuted(
                        f"Final MT5 spread {spread_points:.1f} points exceeds "
                        f"the {'scalp' if scalp_order else 'setup'} limit {spread_limit:.1f}; "
                        "order_send was not called."
                    )
                live_exec_price = live_ask if direction == TradeDirection.BUY else live_bid
                price = normalize_price(live_exec_price, digits)

                if expected_price is not None and point > 0:
                    slippage_points = adverse_slippage_points(
                        direction, float(expected_price), live_exec_price, point
                    )
                    if slippage_points > float(settings.max_slippage_points):
                        log.warning(
                            "MT5 order rejected for slippage: symbol=%s direction=%s "
                            "expected_price=%.5f live_bid=%.5f live_ask=%.5f "
                            "tick_time=%s tick_age_s=%.2f spread_price=%.5f "
                            "spread_points=%.1f slippage_points=%.1f maximum=%.1f",
                            resolved, direction.value, float(expected_price), live_bid,
                            live_ask, tick_time.isoformat(), tick_age, spread_price,
                            spread_points, slippage_points,
                            float(settings.max_slippage_points),
                        )
                        raise BrokerOrderNotExecuted(
                            f"Slippage {slippage_points:.1f} adverse points exceeds maximum "
                            f"{float(settings.max_slippage_points):.1f}; fresh tick "
                            f"bid={live_bid:.5f} ask={live_ask:.5f} at {tick_time.isoformat()}. "
                            "No order was sent."
                        )

                request = {
                    "action": mt5.TRADE_ACTION_DEAL,
                    "symbol": resolved,
                    "volume": float(norm_vol),
                    "type": order_type,
                    "price": float(price),
                    "sl": float(normalize_price(stop_loss, digits)) if stop_loss is not None else 0.0,
                    "tp": float(normalize_price(take_profit, digits)) if take_profit is not None else 0.0,
                    "deviation": self.deviation_points,
                    "magic": int(magic) if magic is not None else 202601,
                    "comment": (comment or "BULLIONYX")[:31],
                    "type_time": mt5.ORDER_TIME_GTC,
                    "type_filling": filling_mode,
                }
                result = mt5.order_send(request)
                last_result = result
                if result is None:
                    raise BrokerError(f"MT5 order_send() returned None (last_error={mt5.last_error()})")
                if result.retcode == retcode_client_disabled:
                    raise BrokerOrderNotExecuted(
                        "MT5 rejected order with retcode=10027: Algo Trading is disabled "
                        "by the MT5 terminal. Enable Algo Trading in the terminal; no retry "
                        "will be attempted."
                    )
                if result.retcode in (retcode_done, retcode_done_partial):
                    is_partial = result.retcode == retcode_done_partial
                    filled_volume = float(
                        getattr(result, "volume", 0.0)
                        or (0.0 if is_partial else norm_vol)
                    )
                    if not math.isfinite(filled_volume) or filled_volume <= 0:
                        raise BrokerError(
                            "MT5 reported an executed order without a trustworthy filled volume; "
                            "the execution is uncertain and must be reconciled before retrying."
                        )
                    if filled_volume > norm_vol + max(spec.lot_step, 1e-8):
                        raise BrokerError(
                            f"MT5 reported fill volume {filled_volume} above requested {norm_vol}; "
                            "manual reconciliation is required."
                        )
                    position_ticket = getattr(result, "position", 0) or None
                    order_ticket = getattr(result, "order", 0) or getattr(result, "deal", 0)
                    return BrokerOrder(
                        ticket=order_ticket,
                        symbol=resolved,
                        type=f"market_{direction.value}",
                        volume=filled_volume,
                        price_open=float(getattr(result, "price", price) or price),
                        sl=normalize_price(stop_loss, digits),
                        tp=normalize_price(take_profit, digits),
                        state="partial" if is_partial else "filled",
                        time_setup=datetime.now(timezone.utc),
                        magic=magic,
                        comment=request["comment"],
                        position_ticket=position_ticket,
                    )
                if result.retcode not in (retcode_requote, retcode_price_changed) or attempt == 1:
                    break
            placed_retcode = getattr(mt5, "TRADE_RETCODE_PLACED", 10008)
            if getattr(last_result, "retcode", None) == placed_retcode:
                # PLACED is not the same as DONE. Do not release the execution
                # reservation until history confirms whether the broker filled it.
                raise BrokerError(
                    "MT5 returned TRADE_RETCODE_PLACED without a confirmed fill; "
                    "execution outcome is uncertain and requires reconciliation."
                )
            raise BrokerOrderNotExecuted(
                f"MT5 confirmed order rejection: retcode={getattr(last_result, 'retcode', None)}, "
                f"comment={getattr(last_result, 'comment', '')}; no position was filled."
            )

        order = await self._run(_send)
        log.info(
            "MT5 order filled: ticket=%s symbol=%s price=%.2f volume=%.2f",
            order.ticket, order.symbol, order.price_open, order.volume,
        )
        return order

    async def close_position(
        self,
        position_ticket: int | str,
        volume: float | None = None,
        comment: str = "",
    ) -> BrokerOrder:
        if self.process_isolated: return await self._agent_call("close_position", position_ticket, volume, comment)
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")

        def _close():
            mt5 = self._mt5
            positions = mt5.positions_get(ticket=int(position_ticket))
            if not positions:
                raise BrokerError(f"MT5 position {position_ticket} not found")
            pos = positions[0]
            symbol = str(pos.symbol)
            info = mt5.symbol_info(symbol)
            digits = int(getattr(info, "digits", 2)) if info else 2
            filling_mode = self._select_filling_mode(mt5, info) if info else getattr(mt5, "ORDER_FILLING_IOC", 1)
            close_volume = float(volume) if volume is not None else float(pos.volume)
            terminal = mt5.terminal_info()
            if terminal is None or not bool(getattr(terminal, "connected", False)):
                raise BrokerError("MT5 terminal is disconnected; close order blocked.")
            if not bool(getattr(terminal, "trade_allowed", False)) or bool(
                getattr(terminal, "tradeapi_disabled", True)
            ):
                raise BrokerError(
                    "MT5 Algo Trading is disabled; terminal permissions block the close order."
                )

            tick = mt5.symbol_info_tick(symbol)
            if tick is None:
                raise BrokerError(f"MT5 symbol_info_tick({symbol}) returned None")
            raw_tick_time = getattr(tick, "time_msc", None)
            if raw_tick_time and float(raw_tick_time) > 0:
                tick_time = mt5_server_time_to_utc(
                    float(raw_tick_time) / 1000.0, self.server_utc_offset_hours
                )
            else:
                raw_tick_time = getattr(tick, "time", None)
                tick_time = mt5_server_time_to_utc(
                    raw_tick_time, self.server_utc_offset_hours
                ) if raw_tick_time is not None else None
            settings = get_settings()
            max_tick_age = max(
                0.5,
                min(
                    float(getattr(settings, "mt5_order_tick_max_age_seconds", 3.0)),
                    float(settings.max_tick_age_seconds),
                ),
            )
            if tick_time is None:
                raise BrokerError(f"MT5 {symbol} close tick has no valid timestamp.")
            tick_age = (datetime.now(timezone.utc) - tick_time).total_seconds()
            if tick_age < -5.0 or tick_age > max_tick_age:
                raise BrokerError(
                    f"MT5 {symbol} close tick is not fresh ({tick_age:.2f}s old; "
                    f"allowed range -5.00..{max_tick_age:.2f}s); close order blocked."
                )
            live_bid = float(tick.bid)
            live_ask = float(tick.ask)
            spread_price = max(0.0, live_ask - live_bid)
            spread_points = spread_price / float(getattr(info, "point", 0.01) or 0.01)
            close_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.ORDER_TYPE_BUY else mt5.ORDER_TYPE_BUY
            close_price = normalize_price(live_bid if pos.type == mt5.ORDER_TYPE_BUY else live_ask, digits)
            log.info(
                "MT5 close quote validated: ticket=%s symbol=%s bid=%.5f ask=%.5f "
                "tick_time=%s age_s=%.2f spread_price=%.5f spread_points=%.1f",
                position_ticket, symbol, live_bid, live_ask, tick_time.isoformat(),
                tick_age, spread_price, spread_points,
            )
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": close_volume,
                "type": close_type,
                "position": int(position_ticket),
                "price": float(close_price),
                "deviation": self.deviation_points,
                "magic": int(pos.magic) if pos.magic else 202601,
                "comment": (comment or "BULLIONYX close")[:31],
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": filling_mode,
            }
            result = mt5.order_send(request)
            if result is None:
                raise BrokerError("MT5 order_send(close) returned None")
            if result.retcode == getattr(mt5, "TRADE_RETCODE_CLIENT_DISABLES_AT", 10027):
                raise BrokerError(
                    "MT5 close_position rejected with retcode=10027: Algo Trading is disabled "
                    "in the MT5 terminal. Enable Algo Trading before retrying the close."
                )
            retcode_done = getattr(mt5, "TRADE_RETCODE_DONE", 10009)
            retcode_partial = getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010)
            if result.retcode not in (retcode_done, retcode_partial):
                raise BrokerError(f"MT5 close_position failed: retcode={result.retcode}, comment={result.comment}")
            is_partial = result.retcode == retcode_partial
            filled_volume = float(
                getattr(result, "volume", 0.0)
                or (0.0 if is_partial else close_volume)
            )
            if not math.isfinite(filled_volume) or filled_volume <= 0:
                raise BrokerError(
                    "MT5 reported a close without a trustworthy executed volume; "
                    "position status must be reconciled before retrying."
                )
            if filled_volume > close_volume + 1e-8:
                raise BrokerError("MT5 close fill exceeds requested close volume; reconciliation required.")
            return BrokerOrder(
                ticket=getattr(result, "order", 0) or getattr(result, "deal", 0),
                symbol=symbol,
                type="market_close",
                volume=filled_volume,
                price_open=float(result.price),
                sl=None,
                tp=None,
                state="partial" if is_partial else "filled",
                time_setup=datetime.now(timezone.utc),
                comment=request["comment"],
                position_ticket=position_ticket,
            )

        return await self._run(_close)

    async def modify_position(
        self,
        position_ticket: int | str,
        stop_loss: float | None = None,
        take_profit: float | None = None,
    ) -> BrokerPosition:
        if self.process_isolated: return await self._agent_call("modify_position", position_ticket, stop_loss, take_profit)
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")

        def _modify():
            mt5 = self._mt5
            positions = mt5.positions_get(ticket=int(position_ticket))
            if not positions:
                raise BrokerError(f"MT5 position {position_ticket} not found")
            pos = positions[0]
            symbol = str(pos.symbol)
            info = mt5.symbol_info(symbol)
            digits = int(getattr(info, "digits", 2)) if info else 2
            new_sl = float(normalize_price(stop_loss, digits)) if stop_loss is not None else float(pos.sl or 0.0)
            new_tp = float(normalize_price(take_profit, digits)) if take_profit is not None else float(pos.tp or 0.0)
            request = {
                "action": mt5.TRADE_ACTION_SLTP,
                "symbol": symbol,
                "position": int(position_ticket),
                "sl": new_sl,
                "tp": new_tp,
            }
            result = mt5.order_send(request)
            if result is None:
                raise BrokerError("MT5 order_send(SLTP) returned None")
            if result.retcode != getattr(mt5, "TRADE_RETCODE_DONE", 10009):
                raise BrokerError(f"MT5 modify_position failed: retcode={result.retcode}, comment={result.comment}")
            updated = mt5.positions_get(ticket=int(position_ticket))
            if not updated:
                raise BrokerError(f"MT5 position {position_ticket} not found after modification")
            up = updated[0]
            return BrokerPosition(
                ticket=up.ticket,
                symbol=str(up.symbol),
                type="buy" if up.type == mt5.ORDER_TYPE_BUY else "sell",
                volume=float(up.volume),
                price_open=float(up.price_open),
                sl=float(up.sl) if up.sl else None,
                tp=float(up.tp) if up.tp else None,
                price_current=float(up.price_current),
                profit=float(up.profit),
                swap=float(up.swap),
                comment=str(up.comment),
                magic=int(up.magic) if up.magic else None,
                time=mt5_server_time_to_utc(getattr(up, "time", None), self.server_utc_offset_hours),
                updated_at=datetime.now(timezone.utc),
            )

        return await self._run(_modify)

    async def cancel_order(self, order_ticket: int | str) -> bool:
        if self.process_isolated: return await self._agent_call("cancel_order", order_ticket)
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")

        def _cancel():
            mt5 = self._mt5
            result = mt5.order_send({
                "action": mt5.TRADE_ACTION_REMOVE,
                "order": int(order_ticket),
            })
            if result is None:
                return False
            return result.retcode == getattr(mt5, "TRADE_RETCODE_DONE", 10009)

        return await self._run(_cancel)

    async def get_candles(
        self, symbol: str, timeframe: str = "M15", count: int = 200, *,
        allow_stale: bool = False,
    ) -> list[Candle]:
        # The isolated worker receives the opt-in explicitly. Strategy calls
        # retain the secure default (allow_stale=False).
        if self.process_isolated:
            return await self._agent_call(
                "get_candles", symbol, timeframe, count, allow_stale=allow_stale
            )
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")

        def _fetch():
            mt5 = self._mt5
            resolved = self._resolve_symbol_sync(symbol)
            tf_const = self._timeframe_constant(mt5, timeframe)
            rates = mt5.copy_rates_from_pos(resolved, tf_const, 0, int(count))
            if rates is None or len(rates) == 0:
                return []
            candles: list[Candle] = []
            for r in rates:
                ts = mt5_server_time_to_utc(r["time"], self.server_utc_offset_hours)
                if ts is None:
                    raise BrokerError(f"MT5 returned a candle without a valid timestamp for {resolved} {timeframe}")
                candles.append(Candle(
                    timestamp=ts,
                    open=float(r["open"]),
                    high=float(r["high"]),
                    low=float(r["low"]),
                    close=float(r["close"]),
                    volume=float(r["tick_volume"]) if "tick_volume" in r.dtype.names else None,
                ))
            return candles

        candles = await self._run(_fetch)
        if not candles:
            raise BrokerError(f"MT5 returned no {timeframe} candles for {symbol}")
        candles.sort(key=lambda candle: candle.timestamp)
        previous = None
        for candle in candles:
            values = (candle.open, candle.high, candle.low, candle.close)
            if not all(math.isfinite(value) and value > 0 for value in values):
                raise BrokerError(f"MT5 returned invalid OHLC values for {symbol} {timeframe}")
            if (
                candle.high < max(candle.open, candle.close)
                or candle.low > min(candle.open, candle.close)
                or candle.high < candle.low
            ):
                raise BrokerError(f"MT5 returned structurally invalid OHLC candle for {symbol} {timeframe}")
            if previous is not None and candle.timestamp <= previous:
                raise BrokerError(f"MT5 returned duplicate {timeframe} candle timestamps")
            previous = candle.timestamp
        latest_age = (datetime.now(timezone.utc) - candles[-1].timestamp).total_seconds()
        if latest_age < -5:
            raise BrokerError(f"MT5 {timeframe} candle timestamp is {-latest_age:.1f}s in the future")
        maximum_age = timeframe_to_minutes(timeframe) * 60 + float(
            get_settings().max_tick_age_seconds
        )
        if latest_age > maximum_age and not allow_stale:
            raise BrokerError(
                f"MT5 {timeframe} candles are stale ({latest_age:.1f}s old; maximum {maximum_age:.1f}s)"
            )
        return candles

    async def get_history_deals(
        self,
        start_time: datetime,
        end_time: datetime | None = None,
        symbol: str | None = None,
        position_id: int | str | None = None,
    ) -> list[BrokerDeal]:
        if self.process_isolated:
            return await self._agent_call(
                "get_history_deals", start_time, end_time, symbol,
                position_id=position_id,
            )
        if not self._connected:
            raise BrokerNotConnected("MT5 broker is not connected")

        def _fetch():
            mt5 = self._mt5
            end = end_time or datetime.now(timezone.utc)
            if position_id is not None:
                # MT5's position filter uses DEAL_POSITION_ID / POSITION_IDENTIFIER
                # and retrieves the complete life-cycle for this position.
                try:
                    deals = mt5.history_deals_get(position=int(position_id))
                except (TypeError, ValueError):
                    deals = mt5.history_deals_get(position=position_id)
            else:
                # mt5linux's remote evaluator is safest with primitive epoch
                # values; MetaTrader5 officially accepts seconds since epoch.
                deals = mt5.history_deals_get(
                    int(start_time.timestamp()),
                    int(end.timestamp()),
                )
            if deals is None:
                try:
                    error = mt5.last_error()
                    error_code = int(error[0]) if isinstance(error, (tuple, list)) and error else None
                except Exception:
                    error = "unavailable"
                    error_code = None
                # RES_E_NOT_FOUND (-4) means the requested history is absent,
                # not that MT5 transport failed. Treat it as a legitimate
                # empty result; all other error codes fail the sync closed.
                if error_code in {1, -4}:
                    return []
                query_kind = f"position={position_id}" if position_id is not None else "date range"
                raise BrokerError(
                    f"MT5 history_deals_get({query_kind}) failed: {error}"
                )
            if len(deals) == 0:
                return []
            resolved_filter = self._resolve_symbol_sync(symbol) if symbol else None
            out: list[BrokerDeal] = []
            entry_codes = {
                getattr(mt5, "DEAL_ENTRY_IN", 0): "in",
                getattr(mt5, "DEAL_ENTRY_OUT", 1): "out",
                getattr(mt5, "DEAL_ENTRY_INOUT", 2): "inout",
                getattr(mt5, "DEAL_ENTRY_OUT_BY", 3): "out_by",
            }
            reason_names = (
                "CLIENT", "MOBILE", "WEB", "EXPERT", "SL", "TP", "SO",
                "ROLLOVER", "VMARGIN", "SPLIT", "CORPORATE_ACTION",
            )
            reason_codes = {
                getattr(mt5, f"DEAL_REASON_{name}"): name
                for name in reason_names
                if getattr(mt5, f"DEAL_REASON_{name}", None) is not None
            }
            buy_code = getattr(mt5, "DEAL_TYPE_BUY", 0)
            sell_code = getattr(mt5, "DEAL_TYPE_SELL", 1)
            for d in deals:
                if resolved_filter and str(d.symbol) != resolved_filter:
                    continue
                raw_position_id = getattr(d, "position_id", None)
                if raw_position_id in (None, 0, "0", ""):
                    # Balance, credit, charge and other non-position history
                    # rows are not XAUUSD trades and must not enter analytics.
                    continue
                raw_deal_type = getattr(d, "type", None)
                if raw_deal_type == buy_code:
                    deal_type = "buy"
                elif raw_deal_type == sell_code:
                    deal_type = "sell"
                else:
                    continue
                entry_code = getattr(d, "entry", 1)
                entry_str = entry_codes.get(entry_code, f"unknown:{entry_code}")
                reason_code = getattr(d, "reason", "")
                reason_label = reason_codes.get(reason_code, str(reason_code or ""))
                raw_time = getattr(d, "time", None)
                deal_time = mt5_server_time_to_utc(raw_time, self.server_utc_offset_hours)
                if deal_time is None:
                    log.warning("Ignoring MT5 history deal %s without a valid timestamp", getattr(d, "ticket", "?"))
                    continue
                out.append(BrokerDeal(
                    ticket=d.ticket,
                    order=getattr(d, "order", d.ticket),
                    position_id=raw_position_id,
                    symbol=str(d.symbol),
                    type=deal_type,
                    entry=entry_str,
                    volume=float(d.volume),
                    price=float(d.price),
                    profit=float(getattr(d, "profit", 0.0) or 0.0),
                    swap=float(getattr(d, "swap", 0.0) or 0.0),
                    commission=float(getattr(d, "commission", 0.0) or 0.0),
                    time=deal_time,
                    comment=str(getattr(d, "comment", "")),
                    reason=reason_label,
                    fee=float(getattr(d, "fee", 0.0) or 0.0),
                ))
            return out

        return await self._run(_fetch)


# ---------------------------------------------------------------------------
# Supervised MT5 agent process
# ---------------------------------------------------------------------------


def _mt5_agent_worker(connection, broker_config: dict[str, Any]) -> None:
    """Own the MT5 client in a killable child process supervised by MCP."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    broker = None
    ready_sent = False
    try:
        broker = MT5Broker(**broker_config, process_isolated=False)
        loop.run_until_complete(broker.connect())
        connection.send({"ok": True, "backend": broker._backend})
        ready_sent = True
        while True:
            try:
                request = connection.recv()
            except EOFError:
                break
            method = request.get("method")
            try:
                if method == "__shutdown__":
                    loop.run_until_complete(broker.disconnect())
                    connection.send({"ok": True, "result": True})
                    break
                allowed = {
                    "is_connected", "resolve_symbol", "get_account",
                    "get_instrument_spec", "get_price", "get_terminal_status", "get_positions",
                    "get_orders", "place_order", "close_position",
                    "modify_position", "cancel_order", "get_candles",
                    "get_history_deals",
                }
                if method not in allowed:
                    raise BrokerError(f"Unsupported MT5 agent operation: {method}")
                result = loop.run_until_complete(
                    getattr(broker, method)(
                        *request.get("args", ()), **request.get("kwargs", {})
                    )
                )
                connection.send({"ok": True, "result": result})
            except Exception as exc:
                connection.send({
                    "ok": False,
                    "error_type": type(exc).__name__,
                    "error": f"{type(exc).__name__}: {exc}",
                })
    except Exception as exc:
        if not ready_sent:
            try:
                connection.send({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass
    finally:
        if broker is not None:
            try:
                loop.run_until_complete(broker.disconnect())
            except Exception:
                pass
            broker._executor.shutdown(wait=False, cancel_futures=True)
        loop.close()
        connection.close()


# ---------------------------------------------------------------------------
# Broker factory
# ---------------------------------------------------------------------------


def create_broker(
    broker_type: BrokerType | str | None = None,
    symbol: str | None = None,
) -> Broker:
    """Create a broker instance from settings or an explicit type."""
    settings = get_settings()
    bt = broker_type or settings.broker_type
    if isinstance(bt, str):
        bt = BrokerType(bt)
    sym = symbol or settings.mt5_symbol

    if bt == BrokerType.MOCK:
        return MockBroker(symbol=sym)
    if bt == BrokerType.MT5_LIVE:
        raise BrokerError(
            "MT5_LIVE is disabled in this demo-first BULLIONYX build. "
            "The ALLOW_LIVE_TRADING setting cannot override this hard gate. "
            "Use broker_type=mt5_demo; live execution requires a separate, "
            "deliberate code and deployment change."
        )
    if bt in (BrokerType.MT5_DEMO, BrokerType.MT5_LIVE):
        return MT5Broker(
            symbol=sym,
            login=settings.mt5_login,
            password=settings.mt5_password,
            server=settings.mt5_server,
            path=settings.mt5_path,
            mt5linux_host=settings.mt5linux_host,
            mt5linux_port=settings.mt5linux_port,
            demo_only=(bt == BrokerType.MT5_DEMO),
            deviation_points=int(settings.max_slippage_points),
            server_utc_offset_hours=float(settings.mt5_server_utc_offset_hours),
            request_timeout_seconds=float(settings.mt5_request_timeout_seconds),
            connect_timeout_seconds=float(settings.mt5_connect_timeout_seconds),
            heartbeat_timeout_seconds=float(settings.mt5_heartbeat_timeout_seconds),
            initialize_timeout_ms=int(settings.mt5_initialize_timeout_ms),
            process_isolated=bool(settings.mt5_process_isolation),
        )
    raise ValueError(f"Unsupported broker type: {bt}")
