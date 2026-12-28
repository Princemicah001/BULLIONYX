"""Shared data types for the BULLIONYX trading system.

All types are deterministic Python dataclasses/pydantic models so that the
risk engine and execution layer can operate independently of the LLM.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class TradeDirection(str, Enum):
    BUY = "buy"
    SELL = "sell"
    NO_TRADE = "no_trade"


class SetupType(str, Enum):
    SETUP = "setup"
    SCALP = "scalp"


class TradingMode(str, Enum):
    SETUP = "setup"
    SCALP = "scalp"
    BOTH = "both"


@dataclass
class Candle:
    """A single OHLCV candle."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None


class TradeStatus(str, Enum):
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED_RISK = "rejected_risk"
    REJECTED_HUMAN = "rejected_human"
    SUBMITTED = "submitted"
    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"
    OPEN = "open"
    CLOSED = "closed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class MarketCondition(str, Enum):
    TRENDING = "trending"
    RANGING = "ranging"
    VOLATILE = "volatile"
    UNSTABLE = "unstable"


class BrokerType(str, Enum):
    MT5_DEMO = "mt5_demo"
    MT5_LIVE = "mt5_live"
    MOCK = "mock"


@dataclass
class InstrumentSpec:
    """Instrument specifications from the broker (e.g. Exness XAUUSD)."""

    symbol: str
    base_currency: str = "XAU"
    quote_currency: str = "USD"
    digits: int = 2
    point: float = 0.01
    tick_size: float = 0.01
    tick_value: float = 1.0
    contract_size: float = 100.0  # ounces per lot for XAUUSD
    min_lot: float = 0.01
    max_lot: float = 500.0
    lot_step: float = 0.01
    spread: float = 0.0  # current spread in points, updated live
    swap_long: float = 0.0
    swap_short: float = 0.0
    margin_currency: str = "USD"
    trade_allowed: bool = True
    source: str = "broker"
    updated_at: datetime | None = None


@dataclass
class BrokerAccount:
    """Live account state from the broker."""

    login: int | str
    balance: float
    equity: float
    margin: float
    free_margin: float
    margin_level: float | None = None
    currency: str = "USD"
    leverage: int | None = None
    server: str | None = None
    trade_allowed: bool = True
    connected_at: datetime | None = None
    updated_at: datetime | None = None
    profit: float = 0.0  # floating account P&L reported by MT5 account_info()

    @property
    def usable_equity(self) -> float:
        """Equity available for new risk after reserving margin for open positions."""
        return max(0.0, self.equity - self.margin)


@dataclass
class BrokerPrice:
    """A live executable price quote from the broker."""

    symbol: str
    bid: float
    ask: float
    spread: float  # spread in price units OR MT5 points (use spread_points/spread_price)
    timestamp: datetime
    source: str = "broker"
    point: float = 0.01

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread_price(self) -> float:
        """Spread in quote currency price units (e.g. $0.20 on XAUUSD)."""
        return max(0.0, round(self.ask - self.bid, 6))

    @property
    def spread_points(self) -> float:
        """Spread in MT5 points (e.g. 20.0 points when spread=$0.20 and point=0.01)."""
        if self.point and self.point > 0:
            return round(self.spread_price / self.point, 2)
        return round(self.spread_price, 2)

    def is_stale(self, max_age_seconds: float, now: datetime | None = None) -> bool:
        ref = now or datetime.now(timezone.utc)
        ts = self.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (ref - ts).total_seconds() > max_age_seconds


@dataclass
class BrokerDeal:
    """A historical executed deal returned by the broker for reconciliation."""

    ticket: int | str
    order: int | str
    position_id: int | str
    symbol: str
    type: str  # "buy" | "sell"
    entry: str  # "in" | "out" | "inout" | "out_by"
    volume: float
    price: float
    profit: float
    swap: float = 0.0
    commission: float = 0.0
    time: datetime | None = None
    comment: str = ""
    reason: str = ""
    fee: float = 0.0  # MT5 DEAL_FEE, separate from DEAL_COMMISSION


@dataclass
class BrokerPosition:
    """An open position returned by the broker."""

    ticket: int | str
    symbol: str
    type: str  # "buy" or "sell"
    volume: float
    price_open: float
    sl: float | None
    tp: float | None
    price_current: float
    profit: float
    swap: float
    comment: str
    magic: int | None = None
    time: datetime | None = None
    updated_at: datetime | None = None
    position_id: int | str | None = None  # MT5 POSITION_IDENTIFIER used by history deals


@dataclass
class BrokerOrder:
    """A pending order returned by the broker."""

    ticket: int | str
    symbol: str
    type: str  # "buy_limit", "sell_limit", "buy_stop", "sell_stop"
    volume: float
    price_open: float
    sl: float | None
    tp: float | None
    state: str
    time_setup: datetime | None = None
    magic: int | None = None
    comment: str = ""
    position_ticket: int | str | None = None


@dataclass
class MarketConditions:
    """Synthesized view of current market regime."""

    condition: MarketCondition
    trend_direction: str  # "bullish", "bearish", "neutral"
    trend_strength: float  # 0-1
    support_levels: list[float] = field(default_factory=list)
    resistance_levels: list[float] = field(default_factory=list)
    key_levels: list[float] = field(default_factory=list)
    volatility: float = 0.0  # normalized 0-1
    session: str = "unknown"
    spread: float = 0.0
    timestamp: datetime | None = None


@dataclass
class FundamentalAssessment:
    """Macroeconomic and news context for a trade decision."""

    real_yields: str | None = None  # "rising" | "falling" | "stable"
    dollar_strength: str | None = None  # "strong" | "weak" | "neutral"
    inflation_pressure: str | None = None  # "high" | "moderate" | "low"
    fed_policy: str | None = None  # "hawkish" | "dovish" | "neutral"
    employment: str | None = None  # "strong" | "weak" | "neutral"
    vix_market_stress: str | None = None  # "elevated" | "normal" | "low"
    cftc_positioning: str | None = None  # "crowded_long" | "crowded_short" | "neutral"
    news_risk: str | None = None  # "high" | "medium" | "low"
    key_events: list[str] = field(default_factory=list)
    supporting_factors: list[str] = field(default_factory=list)
    opposing_factors: list[str] = field(default_factory=list)
    net_bias: str = "neutral"  # "bullish" | "bearish" | "neutral"
    confidence: float = 0.0  # 0-1
    timestamp: datetime | None = None


@dataclass
class TradeSignal:
    """Output from the technical strategy engine.

    A structured trading signal with full reasoning and evidence.
    """

    signal_id: str
    symbol: str
    direction: TradeDirection
    entry_price: float | None
    stop_loss: float | None
    take_profit: float | None
    confidence: float  # 0-1, evidence-based not fabricated
    reasoning: str
    evidence: list[str] = field(default_factory=list)
    market_conditions: MarketConditions | None = None
    timeframe_alignment: dict[str, Any] = field(default_factory=dict)
    technical_score: float = 0.0  # 0-1
    setup_type: SetupType = SetupType.SETUP
    timeframe: str = "M15"
    invalidation: str = ""
    atr: float = 0.0
    timestamp: datetime | None = None
    source: str = "strategy_engine"

    def __post_init__(self) -> None:
        if self.timestamp is None:
            self.timestamp = datetime.now(timezone.utc)


@dataclass
class TradeProposal:
    """Output from the decision engine.

    Combines technical signal, fundamental assessment, and risk-adjusted
    sizing into a single trade decision ready for human approval.
    """

    proposal_id: str
    symbol: str
    direction: TradeDirection
    entry_price: float | None
    stop_loss: float | None
    take_profit: float | None
    position_size_lots: float
    risk_amount_usd: float
    risk_reward_ratio: float
    confidence: float
    reasoning: str
    evidence: list[str] = field(default_factory=list)
    technical_signal: TradeSignal | None = None
    fundamental_assessment: FundamentalAssessment | None = None
    conflicting_evidence: list[str] = field(default_factory=list)
    market_conditions: MarketConditions | None = None
    status: TradeStatus = TradeStatus.PENDING_APPROVAL
    rejection_reason: str | None = None
    approved_by: str | None = None
    approved_at: datetime | None = None
    setup_type: SetupType = SetupType.SETUP
    timeframe: str = "M15"
    invalidation: str = ""
    contract_size: float = 100.0
    slippage_points: float = 0.0
    timestamp: datetime | None = None

    def __post_init__(self) -> None:
        if self.timestamp is None:
            self.timestamp = datetime.now(timezone.utc)

    @property
    def is_tradable(self) -> bool:
        return (
            self.direction in (TradeDirection.BUY, TradeDirection.SELL)
            and self.entry_price is not None
            and self.stop_loss is not None
        )

    @property
    def risk_per_lot_usd(self) -> float:
        """Risk per lot in USD based on stop distance and contract size."""
        if self.entry_price is None or self.stop_loss is None:
            return 0.0
        stop_distance = abs(self.entry_price - self.stop_loss)
        return stop_distance * self.contract_size

    @property
    def computed_rr_ratio(self) -> float:
        if self.entry_price is None or self.stop_loss is None or self.take_profit is None:
            return 0.0
        risk = abs(self.entry_price - self.stop_loss)
        reward = abs(self.take_profit - self.entry_price)
        return round(reward / risk, 4) if risk > 0 else 0.0


@dataclass
class RiskCheckResult:
    """Deterministic risk engine output. Independent of LLM."""

    passed: bool
    violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    max_position_size_lots: float = 0.0
    adjusted_position_size_lots: float = 0.0
    risk_amount_usd: float = 0.0
    daily_loss_used_usd: float = 0.0
    daily_loss_limit_usd: float = 0.0
    exposure_used_usd: float = 0.0
    exposure_limit_usd: float = 0.0
    open_positions_count: int = 0
    max_positions: int = 0
    current_drawdown_pct: float = 0.0
    max_drawdown_pct: float = 0.0
    timestamp: datetime | None = None

    def __post_init__(self) -> None:
        if self.timestamp is None:
            self.timestamp = datetime.now(timezone.utc)


@dataclass
class TradeRecord:
    """Journal entry for every trade signal, decision, and outcome."""

    trade_id: str
    proposal_id: str | None = None
    signal_id: str | None = None
    symbol: str = ""
    direction: TradeDirection = TradeDirection.NO_TRADE
    entry_price: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    position_size_lots: float = 0.0
    risk_amount_usd: float = 0.0
    status: TradeStatus = TradeStatus.PENDING_APPROVAL
    broker_order_id: str | None = None
    broker_position_ticket: str | None = None
    open_order_id: str | None = None
    close_price: float | None = None
    pnl_usd: float | None = None
    pnl_pips: float | None = None
    duration_minutes: int | None = None
    exit_reason: str | None = None
    rejection_reason: str | None = None
    created_at: datetime | None = None
    submitted_at: datetime | None = None
    filled_at: datetime | None = None
    closed_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.created_at is None:
            self.created_at = datetime.now(timezone.utc)


@dataclass
class PerformanceMetrics:
    """Aggregate performance statistics for evaluation."""

    period_start: datetime | None = None
    period_end: datetime | None = None
    total_trades: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    breakeven_trades: int = 0
    win_rate: float = 0.0
    total_pnl_usd: float = 0.0
    gross_profit_usd: float = 0.0
    gross_loss_usd: float = 0.0
    profit_factor: float = 0.0
    average_win_usd: float = 0.0
    average_loss_usd: float = 0.0
    average_pnl_usd: float = 0.0
    max_drawdown_usd: float = 0.0
    max_drawdown_pct: float = 0.0
    expectancy_usd: float = 0.0
    average_rr_ratio: float = 0.0
    sharpe_ratio: float | None = None
    max_consecutive_losses: int = 0
    max_consecutive_wins: int = 0
    trades_by_direction: dict[str, int] = field(default_factory=dict)
    trades_by_condition: dict[str, int] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a strict-JSON-safe dictionary (inf/nan converted to None)."""
        def _clean(v: Any) -> Any:
            if isinstance(v, float) and (math.isinf(v) or math.isnan(v)):
                return None
            if isinstance(v, datetime):
                return v.isoformat()
            if isinstance(v, dict):
                return {k: _clean(val) for k, val in v.items()}
            if isinstance(v, list):
                return [_clean(item) for item in v]
            return v

        return _clean({
            "period_start": self.period_start,
            "period_end": self.period_end,
            "total_trades": self.total_trades,
            "winning_trades": self.winning_trades,
            "losing_trades": self.losing_trades,
            "breakeven_trades": self.breakeven_trades,
            "win_rate": self.win_rate,
            "total_pnl_usd": self.total_pnl_usd,
            "gross_profit_usd": self.gross_profit_usd,
            "gross_loss_usd": self.gross_loss_usd,
            "profit_factor": self.profit_factor,
            "average_win_usd": self.average_win_usd,
            "average_loss_usd": self.average_loss_usd,
            "average_pnl_usd": self.average_pnl_usd,
            "max_drawdown_usd": self.max_drawdown_usd,
            "max_drawdown_pct": self.max_drawdown_pct,
            "expectancy_usd": self.expectancy_usd,
            "average_rr_ratio": self.average_rr_ratio,
            "sharpe_ratio": self.sharpe_ratio,
            "max_consecutive_losses": self.max_consecutive_losses,
            "max_consecutive_wins": self.max_consecutive_wins,
            "trades_by_direction": self.trades_by_direction,
            "trades_by_condition": self.trades_by_condition,
            "metadata": self.metadata,
        })
