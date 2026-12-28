from pathlib import Path


def test_trading_dashboard_inline_javascript_has_valid_template_literals():
    html = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.html"
    ).read_text(encoding="utf-8")

    # Escaped JS template delimiters outside a string make the whole inline
    # script fail to parse, preventing refreshAll() and WebSocket startup.
    assert "\\`" not in html
    assert "\\${" not in html
    assert "api(`/candles?timeframe=${encodeURIComponent(tf)}&count=180`)" in html

def test_mock_dashboard_account_is_readable_under_mt5_demo_environment(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from gie.config import Settings
    from gie.trading.broker import BrokerError, MockBroker
    from gie.trading.dashboard import dashboard_app, reset_dashboard_state
    from gie.trading.journal import TradeJournal

    class StaleQuoteBroker(MockBroker):
        async def get_price(self, symbol: str):
            raise BrokerError("MT5 quote is stale (35000.0s old; maximum 30.0s)")

        async def get_candles(self, symbol: str, timeframe: str = "M15", count: int = 120):
            raise BrokerError("MT5 M15 candles are stale")

    settings = Settings(
        _env_file=None,
        broker_type="mt5_demo",
        mt5_server="MetaQuotes-Demo",
        mt5_symbol="XAUUSD",
        api_read_token="unit-test-read-token",
        journal_backend="sqlite",
        journal_sqlite_path=tmp_path / "dashboard-settings.db",
    )
    monkeypatch.setattr("gie.trading.dashboard.get_settings", lambda: settings)
    broker = StaleQuoteBroker()
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "dashboard-test.db",
    )
    reset_dashboard_state(broker=broker, journal=journal)
    try:
        with TestClient(
            dashboard_app,
            headers={"Authorization": "Bearer unit-test-read-token"},
        ) as client:
            assert client.get("/api/v1/account").status_code == 200
            assert client.get("/api/v1/price").status_code == 503
            assert client.get("/api/v1/candles").status_code == 503
    finally:
        reset_dashboard_state()


def test_mt5_demo_execution_guard_still_requires_real_demo_broker():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.py"
    ).read_text(encoding="utf-8")
    start = source.index("async def _require_safe_demo_writes")
    end = source.index("\n\ndef get_journal", start)
    guard = source[start:end]
    assert 'settings.broker_type != "mt5_demo"' in guard
    assert "isinstance(broker, MT5Broker)" in guard
    assert 'getattr(broker, "demo_only", False)' in guard
