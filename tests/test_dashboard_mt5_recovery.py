from __future__ import annotations

import asyncio

from gie.config import Settings
from gie.trading import dashboard
from gie.trading.broker import MT5Broker
from gie.trading.types import BrokerAccount


def test_dashboard_write_preflight_starts_missing_supervised_mt5_worker(monkeypatch):
    monkeypatch.setenv("BULLIONYX_ENABLE_DEMO_TRADING", "true")
    settings = Settings(
        _env_file=None,
        broker_type="mt5_demo",
        mt5_server="MetaQuotes-Demo",
        allow_live_trading=False,
    )
    broker = MT5Broker(
        symbol="XAUUSD",
        server="MetaQuotes-Demo",
        demo_only=True,
    )
    state = {"connected": False, "connect_calls": 0}

    async def is_connected():
        return state["connected"]

    async def connect():
        state["connect_calls"] += 1
        state["connected"] = True

    async def get_account():
        return BrokerAccount(
            login="8139",
            balance=1000.0,
            equity=1000.0,
            margin=0.0,
            free_margin=1000.0,
            currency="USD",
            leverage=100,
            server="MetaQuotes-Demo",
            trade_allowed=True,
        )

    async def get_broker():
        return broker

    broker.is_connected = is_connected
    broker.connect = connect
    broker.get_account = get_account

    monkeypatch.setattr(dashboard, "get_settings", lambda: settings)
    monkeypatch.setattr(dashboard, "get_broker", get_broker)

    result = asyncio.run(dashboard._require_safe_demo_writes())

    assert result is broker
    assert state["connect_calls"] == 1
    assert state["connected"] is True



def test_strategy_radar_history_api_returns_recent_persisted_events(monkeypatch):
    events = [
        {"strategy_id": "S04", "state": "NO_SETUP", "evaluated_at": "2026-12-28T10:00:00+00:00"},
        {"strategy_id": "S06", "state": "TRIGGERED", "evaluated_at": "2026-12-28T10:05:00+00:00"},
    ]

    class MemoryJournal:
        def get_state(self, key, default=None):
            return {
                "xau_strategy_brain_evaluation_history": events,
                "xau_strategy_brain_evaluation_history_summary": {
                    "retained_events": 2,
                    "retention_limit": 1500,
                },
            }.get(key, default)

    monkeypatch.setattr(dashboard, "get_journal", lambda: MemoryJournal())

    result = asyncio.run(dashboard.strategy_radar_history(limit=1))

    assert result["symbol"] == "XAUUSD"
    assert result["retained_events"] == 2
    assert result["returned_events"] == 1
    assert result["events"] == [events[-1]]
