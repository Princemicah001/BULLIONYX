from __future__ import annotations
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from gie.config import Settings
from gie.trading.broker import BrokerError, MT5Broker, MockBroker, create_broker
from gie.trading.dashboard import _require_safe_demo_writes, dashboard_app, reset_dashboard_state
from gie.trading.journal import TradeJournal

@pytest.mark.asyncio
async def test_demo_connection_fails_closed_when_account_mode_is_unavailable(monkeypatch):
    fake=MagicMock()
    fake.ACCOUNT_TRADE_MODE_DEMO=0
    fake.initialize.return_value=True
    fake.account_info.return_value=SimpleNamespace(login=123456,server="Exness-MT5Demo7",trade_mode=None)
    monkeypatch.setitem(__import__("sys").modules,"mt5linux",None)
    monkeypatch.setitem(__import__("sys").modules,"metatraderx",None)
    monkeypatch.setitem(__import__("sys").modules,"MetaTrader5",fake)
    broker=MT5Broker(demo_only=True)
    try:
        with pytest.raises(BrokerError,match="SAFETY BLOCK"):
            await broker.connect()
        fake.shutdown.assert_called_once()
    finally:
        broker._executor.shutdown(wait=True)

def test_connection_endpoint_reports_read_only_market_telemetry(monkeypatch,tmp_path):
    settings=Settings(_env_file=None,broker_type="mock",mt5_symbol="XAUUSD",
        journal_backend="sqlite",journal_sqlite_path=tmp_path/"trading.db")
    monkeypatch.setattr("gie.trading.dashboard.get_settings",lambda:settings)
    broker=MockBroker()
    journal=TradeJournal(backend="sqlite",sqlite_path=tmp_path/"journal.db")
    reset_dashboard_state(broker=broker,journal=journal)
    try:
        with TestClient(dashboard_app) as client:
            response=client.get("/api/v1/connection")
        assert response.status_code==200
        body=response.json()
        assert body["status"]=="connected" and body["connected"] is True
        assert body["demo_only"] is False
        assert body["market"]["bid"]>0 and body["market"]["ask"]>=body["market"]["bid"]
        assert "login" not in body["account"] and body["account"]["login_suffix"]
    finally:
        reset_dashboard_state()


@pytest.mark.asyncio
async def test_mt5_heartbeat_uses_terminal_and_account_rpc():
    fake=MagicMock()
    fake.terminal_info.return_value=SimpleNamespace(connected=False)
    fake.account_info.return_value=SimpleNamespace(login=123456)
    broker=MT5Broker(demo_only=True)
    broker._mt5=fake
    broker._connected=True
    try:
        assert await broker.is_connected() is False
        fake.terminal_info.return_value=SimpleNamespace(connected=True)
        broker._connected=True
        assert await broker.is_connected() is True
        fake.terminal_info.assert_called()
        fake.account_info.assert_called()
    finally:
        broker._executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_mt5_quote_rejects_stale_tick():
    fake=MagicMock()
    fake.symbol_info.return_value=SimpleNamespace(point=0.01)
    fake.symbol_info_tick.return_value=SimpleNamespace(
        bid=2600.0,
        ask=2600.2,
        time=int(datetime.now(timezone.utc).timestamp())-120,
    )
    fake.symbol_select.return_value=True
    broker=MT5Broker(demo_only=True)
    broker._mt5=fake
    broker._connected=True
    try:
        with pytest.raises(BrokerError,match="stale"):
            await broker.get_price("XAUUSD")
    finally:
        broker._executor.shutdown(wait=True)



@pytest.mark.asyncio
async def test_dashboard_execution_blocks_live_enabled(monkeypatch):
    unsafe_live=Settings(_env_file=None,broker_type="mt5_demo",
        allow_live_trading=True,require_human_approval=False,mt5_server="Exness-MT5DemoX")
    monkeypatch.setattr("gie.trading.dashboard.get_settings",lambda:unsafe_live)
    with pytest.raises(HTTPException,match="ALLOW_LIVE_TRADING"):
        await _require_safe_demo_writes()


@pytest.mark.asyncio
async def test_dashboard_demo_write_gate_accepts_approval_disabled(monkeypatch):
    settings=Settings(_env_file=None,broker_type="mt5_demo",
        allow_live_trading=False,require_human_approval=False,mt5_server="Exness-MT5DemoX")
    monkeypatch.setattr("gie.trading.dashboard.get_settings",lambda:settings)
    monkeypatch.setenv("BULLIONYX_ENABLE_DEMO_TRADING","true")

    class ConnectedDemoBroker(MT5Broker):
        def __init__(self):
            self.demo_only=True

        async def is_connected(self):
            return True

        async def get_account(self):
            return SimpleNamespace(server="Exness-MT5DemoX")

    broker=ConnectedDemoBroker()
    monkeypatch.setattr(
        "gie.trading.dashboard.get_broker",
        AsyncMock(return_value=broker),
    )
    assert await _require_safe_demo_writes() is broker


def test_live_mt5_broker_is_hard_disabled_even_when_setting_is_true(monkeypatch):
    settings=Settings(_env_file=None,broker_type="mt5_live",allow_live_trading=True)
    monkeypatch.setattr("gie.trading.broker.get_settings",lambda:settings)
    with pytest.raises(BrokerError,match="disabled in this demo-first"):
        create_broker("mt5_live",symbol="XAUUSD")

