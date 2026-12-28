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
