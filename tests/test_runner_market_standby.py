from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from gie.trading.broker import BrokerError
from gie.trading.runner import AutonomousTrader, RunnerStatus


class StandbyJournal:
    def get_state(self, key, default=None):
        return default


class StandbyExecution:
    def __init__(self):
        self.monitor_calls = 0

    async def _demo_write_block_reason(self):
        return None

    async def monitor_positions(self):
        self.monitor_calls += 1
        return []


class StandbyBroker:
    def __init__(self, *, quote_error=None, candle_error=None):
        self.quote_error = quote_error
        self.candle_error = candle_error
        self.connected = True

    async def is_connected(self):
        return self.connected

    async def connect(self):
        self.connected = True

    async def get_price(self, symbol):
        assert symbol == "XAUUSD"
        if self.quote_error:
            raise self.quote_error
        return SimpleNamespace(
            timestamp=datetime.now(timezone.utc),
            spread_points=12.0,
        )

    async def get_candles(self, symbol, timeframe, count=2):
        assert symbol == "XAUUSD"
        assert timeframe == "M1"
        if self.candle_error:
            raise self.candle_error
        return [SimpleNamespace(timestamp=datetime.now(timezone.utc))]


def build_runner(broker):
    runner = object.__new__(AutonomousTrader)
    runner.settings = SimpleNamespace(
        broker_type="mt5_demo",
        emergency_shutdown=False,
        max_tick_age_seconds=30.0,
        max_spread_points=50.0,
    )
    runner.auto_execute = True
    runner.broker = broker
    runner.journal = StandbyJournal()
    runner.execution = StandbyExecution()
    runner.status = RunnerStatus()
    return runner


@pytest.mark.asyncio
async def test_autonomous_runner_stays_armed_when_xauusd_quote_is_stale(monkeypatch):
    monkeypatch.setenv("BULLIONYX_ENABLE_AUTONOMOUS_DEMO", "true")
    broker = StandbyBroker(
        quote_error=BrokerError("MT5 quote is stale (6807s old; maximum 30s)")
    )
    runner = build_runner(broker)

    result = await runner.run_cycle()

    assert result["status"] == "waiting_for_market_data"
    assert result["entries_enabled"] is False
    assert runner.status.running is False  # run_cycle does not own the background task
    assert runner.status.broker_connected is True
    assert runner.status.waiting_for_market_data is True
    assert runner.status.market_data_ready is False
    assert runner.status.market_data_wait_reason
    assert runner.status.consecutive_errors == 0
    assert runner.execution.monitor_calls == 0


@pytest.mark.asyncio
async def test_autonomous_runner_stays_armed_when_m1_data_is_stale(monkeypatch):
    monkeypatch.setenv("BULLIONYX_ENABLE_AUTONOMOUS_DEMO", "true")
    broker = StandbyBroker(
        candle_error=BrokerError("MT5 M1 candles are stale (6866s old; maximum 90s)")
    )
    runner = build_runner(broker)

    result = await runner.run_cycle()

    assert result["status"] == "waiting_for_market_data"
    assert "M1" in result["reason"]
    assert runner.status.waiting_for_market_data is True
    assert runner.status.consecutive_errors == 0
    assert runner.execution.monitor_calls == 0


@pytest.mark.asyncio
async def test_market_data_recovery_clears_previous_standby_state():
    runner = build_runner(StandbyBroker())
    runner.status.waiting_for_market_data = True
    runner.status.market_data_ready = False
    runner.status.market_data_wait_reason = "old stale quote reason"
    runner.status.last_error = "old stale quote reason"

    reason = await runner._market_data_wait_reason()

    assert reason is None
    assert runner.status.market_data_ready is True
    assert runner.status.waiting_for_market_data is False
    assert runner.status.market_data_wait_reason is None
    assert runner.status.last_error is None
