from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from gie.config import Settings
from gie.trading.broker import BrokerError, MockBroker
from gie.trading.dry_run import DryRunEngine
from gie.trading.journal import TradeJournal
from gie.trading.types import Candle, SetupType, TradeDirection, TradeProposal, TradeStatus


def _bars(count: int, minutes: int) -> list[Candle]:
    now = datetime.now(timezone.utc)
    bars: list[Candle] = []
    price = 2650.0
    for i in range(count):
        # A deterministic rising series with valid OHLC and a current last bar.
        close = price + 0.25 + ((i % 5) * 0.01)
        bars.append(Candle(
            timestamp=now - timedelta(minutes=minutes * (count - i - 1)),
            open=price,
            high=close + 0.10,
            low=price - 0.10,
            close=close,
            volume=100.0,
        ))
        price = close
    return bars


def _settings(tmp_path, **overrides) -> Settings:
    values = dict(
        _env_file=None,
        broker_type="mt5_demo",
        mt5_symbol="XAUUSD",
        journal_backend="sqlite",
        journal_sqlite_path=tmp_path / "dryrun-journal.db",
        max_risk_per_trade_pct=1.0,
        max_daily_loss_pct=5.0,
        max_drawdown_pct=10.0,
        max_simultaneous_positions=3,
        max_positions_per_symbol=2,
        max_total_exposure_pct=20.0,
        exposure_mode="margin",
        min_risk_reward_ratio=1.5,
        max_spread_points=50.0,
        max_scalp_spread_points=35.0,
        max_slippage_points=10.0,
        max_tick_age_seconds=30.0,
        mandatory_stop_loss=True,
        require_human_approval=True,
        emergency_shutdown=False,
        allow_live_trading=False,
    )
    values.update(overrides)
    return Settings(**values)


class GuardBroker(MockBroker):
    """Mock demo account that fails the test if any broker write method is used."""

    def __init__(self):
        super().__init__(
            symbol="XAUUSD",
            base_price=2650.0,
            spread_price=0.20,
            initial_balance=10000.0,
        )
        self.demo_only = True
        self._backend = "test-mock"
        self.write_calls: list[str] = []
        self.empty_candles = False
        self.inject_candles("M15", _bars(160, 15))
        self.inject_candles("H1", _bars(100, 60))
        self.inject_candles("H4", _bars(100, 240))
        self.set_price(2650.0)

    async def get_candles(self, symbol, timeframe="M15", count=200):
        if self.empty_candles:
            return []
        return await super().get_candles(symbol, timeframe, count)

    async def place_order(self, *args, **kwargs):
        self.write_calls.append("place_order")
        raise AssertionError("Dry run must not place orders")

    async def close_position(self, *args, **kwargs):
        self.write_calls.append("close_position")
        raise AssertionError("Dry run must not close positions")

    async def modify_position(self, *args, **kwargs):
        self.write_calls.append("modify_position")
        raise AssertionError("Dry run must not modify positions")

    async def cancel_order(self, *args, **kwargs):
        self.write_calls.append("cancel_order")
        raise AssertionError("Dry run must not cancel pending orders")


def _proposal() -> TradeProposal:
    return TradeProposal(
        proposal_id="prop-dry-run-test",
        symbol="XAUUSD",
        direction=TradeDirection.BUY,
        entry_price=2650.10,
        stop_loss=2640.10,
        take_profit=2670.10,
        position_size_lots=0.05,
        risk_amount_usd=50.0,
        risk_reward_ratio=2.0,
        confidence=0.8,
        reasoning="deterministic test proposal",
        setup_type=SetupType.SETUP,
        timeframe="M15",
        contract_size=100.0,
        status=TradeStatus.PENDING_APPROVAL,
    )


@pytest.mark.asyncio
async def test_dry_run_generates_risk_checked_review_without_broker_or_journal_writes(tmp_path, monkeypatch):
    import gie.trading.dry_run as dry_run_module

    broker = GuardBroker()
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "dryrun.db")
    settings = _settings(tmp_path)
    expected = _proposal()

    class FakeDecisionEngine:
        def __init__(self, broker, journal, settings):
            assert journal is None  # no proposal or peak-equity writes in the decision pass

        async def evaluate_market(self, setup_type, symbol, persist, broker_candles):
            assert setup_type == SetupType.SETUP
            assert symbol == "XAUUSD"
            assert persist is False
            assert set(broker_candles) == {"M15", "H1", "H4"}
            assert all(broker_candles.values())
            return expected

    monkeypatch.setattr(dry_run_module, "DecisionEngine", FakeDecisionEngine)
    report = await DryRunEngine(broker=broker, journal=journal, settings=settings).run(
        symbol="XAUUSD",
        mode="setup",
    )

    assert report["status"] == "ready_for_human_review"
    assert report["connection"]["demo_mode_verified"] is True
    assert report["proposals"][0]["decision"] == "ready_for_human_review"
    assert report["proposals"][0]["risk_check"]["passed"] is True
    assert report["execution"]["mode"] == "read_only"
    assert report["execution"]["order_submission_attempted"] is False
    assert report["execution"]["orders_submitted"] == 0
    assert report["execution"]["position_state_unchanged_by_this_run"] is True
    assert report["execution"]["journal_proposal_writes"] is False
    assert journal.list_proposals() == []
    assert await journal.get_all(limit=20) == []
    assert journal.get_state("peak_equity") is None
    assert broker.write_calls == []
    assert await broker.is_connected() is False  # dry run cleans up a connection it opened


@pytest.mark.asyncio
async def test_dry_run_blocks_strategy_when_broker_candles_are_missing(tmp_path, monkeypatch):
    import gie.trading.dry_run as dry_run_module

    broker = GuardBroker()
    broker.empty_candles = True
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "missing-bars.db")
    settings = _settings(tmp_path)

    class DecisionMustNotRun:
        def __init__(self, *args, **kwargs):
            pass

        async def evaluate_market(self, *args, **kwargs):
            raise AssertionError("Strategy evaluation must not run with missing MT5 candles")

    monkeypatch.setattr(dry_run_module, "DecisionEngine", DecisionMustNotRun)
    report = await DryRunEngine(broker=broker, journal=journal, settings=settings).run(
        symbol="XAUUSD",
        mode="setup",
    )

    assert report["status"] == "insufficient_market_data"
    assert report["proposals"][0]["decision"] == "blocked"
    assert any(not item["passed"] for item in report["data_quality"].values())
    assert report["execution"]["orders_submitted"] == 0
    assert broker.write_calls == []


@pytest.mark.asyncio
async def test_continuous_runner_dry_run_skips_position_management_and_persistence(tmp_path):
    from gie.trading.runner import AutonomousTrader

    broker = GuardBroker()
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "runner-dryrun.db")
    settings = _settings(tmp_path)

    runner = AutonomousTrader(
        broker=broker,
        journal=journal,
        mode="setup",
        symbols=["XAUUSD"],
        auto_execute=False,
        settings=settings,
    )

    class NoTradeDecision:
        async def _evaluate(self, setup_type, symbol, persist):
            assert setup_type == SetupType.SETUP
            assert symbol == "XAUUSD"
            assert persist is False
            return TradeProposal(
                proposal_id="prop-runner-dry-run",
                symbol="XAUUSD",
                direction=TradeDirection.NO_TRADE,
                entry_price=None,
                stop_loss=None,
                take_profit=None,
                position_size_lots=0.0,
                risk_amount_usd=0.0,
                risk_reward_ratio=0.0,
                confidence=0.0,
                reasoning="test no-trade result",
                setup_type=SetupType.SETUP,
                timeframe="M15",
                status=TradeStatus.CANCELLED,
            )

    async def forbidden_position_management():
        raise AssertionError("Read-only runner must not monitor/modify/close positions")

    runner.decision = NoTradeDecision()
    runner.execution.monitor_positions = forbidden_position_management
    cycle = await runner.run_cycle()

    assert cycle["position_management"] == "skipped_read_only_dry_run"
    assert cycle["executions"] == []
    assert journal.list_proposals() == []
    assert journal.get_state("peak_equity") is None
    assert broker.write_calls == []
    await broker.disconnect()


def test_dry_run_refuses_non_demo_broker_configuration(tmp_path):
    settings = _settings(tmp_path, broker_type="mock")
    with pytest.raises(BrokerError, match="BROKER_TYPE=mt5_demo"):
        DryRunEngine(settings=settings, journal=TradeJournal(
            backend="sqlite",
            sqlite_path=tmp_path / "wrong-broker.db",
        ))
