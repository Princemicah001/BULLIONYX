from __future__ import annotations
from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest
from fastapi.testclient import TestClient
from gie.config import Settings
from gie.trading.broker import BrokerError, MT5Broker, MockBroker
from gie.trading.dashboard import dashboard_app, reset_dashboard_state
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
