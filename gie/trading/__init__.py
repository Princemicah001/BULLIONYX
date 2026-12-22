"""BULLIONYX trading system modules.

Stages 3-7: broker connectivity, strategy engine, risk management,
trade execution, journaling, backtesting and performance evaluation.
"""

from .types import (
    TradeDirection,
    TradeSignal,
    TradeProposal,
    RiskCheckResult,
    TradeRecord,
    BrokerAccount,
    BrokerPrice,
    BrokerPosition,
    BrokerOrder,
    InstrumentSpec,
    MarketConditions,
    FundamentalAssessment,
    PerformanceMetrics,
    TradeStatus,
    MarketCondition,
    BrokerType,
)
from .broker import Broker, BrokerError, BrokerNotConnected, MockBroker, MT5Broker, create_broker
from .strategy import StrategyEngine, StrategyConfig
from .risk import RiskEngine
from .decision import DecisionEngine
from .execution import ExecutionEngine
from .journal import TradeJournal
from .backtest import BacktestEngine
from .runner import AutonomousTrader, RunnerStatus

__all__ = [
    # types
    "TradeDirection",
    "TradeSignal",
    "TradeProposal",
    "RiskCheckResult",
    "TradeRecord",
    "BrokerAccount",
    "BrokerPrice",
    "BrokerPosition",
    "BrokerOrder",
    "InstrumentSpec",
    "MarketConditions",
    "FundamentalAssessment",
    "PerformanceMetrics",
    "TradeStatus",
    "MarketCondition",
    "BrokerType",
    # strategy
    "StrategyConfig",
    # broker
    "Broker",
    "BrokerError",
    "BrokerNotConnected",
    "MockBroker",
    "MT5Broker",
    "create_broker",
    # engines
    "StrategyEngine",
    "RiskEngine",
    "DecisionEngine",
    "ExecutionEngine",
    "TradeJournal",
    "BacktestEngine",
    "AutonomousTrader",
    "RunnerStatus",
]
