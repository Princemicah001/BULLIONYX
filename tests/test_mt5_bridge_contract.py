from __future__ import annotations
import asyncio
import sys
import types
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from gie.config import Settings
from gie.trading.types import BrokerPrice, TradeDirection
import gie.trading.dashboard as dashboard
from gie.trading.broker import (
    BrokerError,
    BrokerOrderNotExecuted,
    MT5Broker,
    MockBroker,
    _install_mt5linux_position_materializer_compat,
    _normalize_mt5linux_position_records,
    adverse_slippage_points,
    create_broker,
)
from gie.trading.dashboard import _require_safe_demo_writes, dashboard_app, reset_dashboard_state
from gie.trading.journal import TradeJournal
import scripts.mt5_bridge as mt5_bridge


def test_mt5linux_materializer_installs_position_id_compat(monkeypatch):
    type_tag = "__mt5linux_type__"
    manager = types.ModuleType("mt5linux._container_manager")

    def strict_materialize(payload):
        if payload.get(type_tag) == "TradePosition":
            if "position_id" not in payload:
                raise TypeError("TradePosition.init() missing position_id")
        return payload

    manager.materialize = strict_materialize
    mt5_types = types.ModuleType("mt5linux.types")
    mt5_types.MT5_TYPE_TAG = type_tag
    mt5_types.MT5_TYPES = {
        "TradePosition": SimpleNamespace(
            _fields=("ticket", "identifier", "position_id")
        )
    }
    package = types.ModuleType("mt5linux")
    package.__path__ = []
    package._container_manager = manager
    package.types = mt5_types

    monkeypatch.setitem(sys.modules, "mt5linux", package)
    monkeypatch.setitem(sys.modules, "mt5linux._container_manager", manager)
    monkeypatch.setitem(sys.modules, "mt5linux.types", mt5_types)

    assert _install_mt5linux_position_materializer_compat() is True
    position = manager.materialize({
        type_tag: "TradePosition",
        "ticket": 801,
        "identifier": 1801,
    })
    assert position["position_id"] == 1801
    assert _install_mt5linux_position_materializer_compat() is True


def test_mt5linux_position_compat_uses_identifier_then_ticket():
    type_tag = "__mt5linux_type__"
    payload = [
        {
            type_tag: "TradePosition",
            "ticket": 701,
            "identifier": 1701,
            "symbol": "XAUUSD",
        },
        {
            type_tag: "TradePosition",
            "ticket": 702,
            "identifier": 0,
            "symbol": "XAUUSD",
        },
        {
            type_tag: "TradePosition",
            "ticket": 703,
            "identifier": 1703,
            "position_id": 2703,
            "symbol": "XAUUSD",
        },
        {
            type_tag: "TradeDeal",
            "ticket": 704,
            "identifier": 1704,
        },
    ]

    normalized = _normalize_mt5linux_position_records(payload, type_tag)

    assert normalized[0]["position_id"] == 1701
    assert normalized[1]["position_id"] == 702
    assert normalized[2]["position_id"] == 2703
    assert "position_id" not in normalized[3]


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


@pytest.mark.asyncio
async def test_connection_endpoint_keeps_terminal_identity_when_xauusd_quote_is_stale(monkeypatch, tmp_path):
    settings = Settings(
        _env_file=None,
        broker_type="mt5_demo",
        mt5_server="MetaQuotes-Demo",
        mt5_symbol="XAUUSD",
        allow_live_trading=False,
        journal_backend="sqlite",
        journal_sqlite_path=tmp_path / "degraded-connection.db",
    )

    class ConnectedButStaleDemoBroker(MT5Broker):
        def __init__(self):
            self.demo_only = True
            self._backend = "mt5linux"
            self._connected = True

        async def is_connected(self):
            return True

        async def get_account(self):
            return SimpleNamespace(
                login=12348139,
                server="MetaQuotes-Demo",
                currency="USD",
                balance=1000.0,
                equity=1000.0,
                trade_allowed=True,
            )

        async def get_terminal_status(self):
            return {
                "connected": True,
                "trade_allowed": True,
                "tradeapi_disabled": False,
                "name": "MetaTrader 5",
                "company": "MetaQuotes Ltd.",
                "build": 6416,
            }

        async def get_instrument_spec(self, symbol):
            return SimpleNamespace(
                symbol=symbol, digits=2, point=0.01, tick_size=0.01,
                contract_size=100.0, min_lot=0.01, max_lot=100.0,
                lot_step=0.01, trade_allowed=True,
            )

        async def get_price(self, symbol):
            raise BrokerError(
                "MT5 quote is stale (5700.0s old; maximum 30.0s)"
            )

        async def get_candles(self, symbol, timeframe="M1", count=2, *, allow_stale=False):
            return []

    broker = ConnectedButStaleDemoBroker()
    monkeypatch.setattr(dashboard, "get_settings", lambda: settings)
    monkeypatch.setattr(dashboard, "get_broker", AsyncMock(return_value=broker))
    monkeypatch.setattr(
        dashboard,
        "get_journal",
        lambda: SimpleNamespace(get_state=lambda key, default=None: default),
    )
    monkeypatch.setattr(dashboard, "_ensure_dashboard_mt5_sync_task", lambda: None)

    result = await dashboard.connection_status()

    assert result["status"] == "degraded"
    assert result["connected"] is True
    assert result["login_verified"] is True
    assert result["account_server_verified"] is True
    assert result["terminal_connected"] is True
    assert result["system_linked"] is True
    assert result["terminal_trade_allowed"] is True
    assert result["market_data_verified"] is False
    assert result["session_ready"] is False
    assert result["trading_ready"] is False
    assert result["market"]["quote_stale"] is True
    assert "quote is stale" in result["market"]["quote_error"]

def test_connection_endpoint_reports_read_only_market_telemetry(monkeypatch,tmp_path):
    settings=Settings(_env_file=None,broker_type="mock",mt5_symbol="XAUUSD",
        api_read_token="unit-test-read-token",
        journal_backend="sqlite",journal_sqlite_path=tmp_path/"trading.db")
    monkeypatch.setattr("gie.trading.dashboard.get_settings",lambda:settings)
    broker=MockBroker()
    journal=TradeJournal(backend="sqlite",sqlite_path=tmp_path/"journal.db")
    reset_dashboard_state(broker=broker,journal=journal)
    try:
        with TestClient(
            dashboard_app,
            headers={"Authorization": "Bearer unit-test-read-token"},
        ) as client:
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
async def test_process_isolated_mt5_agent_startup_is_serialized():
    broker = MT5Broker(demo_only=True, process_isolated=True)
    starts = 0

    async def fake_start_agent_locked():
        nonlocal starts
        if (
            broker._agent_process is not None
            and broker._agent_process.is_alive()
            and broker._connected
        ):
            return
        starts += 1
        broker._agent_process = SimpleNamespace(is_alive=lambda: True)
        await asyncio.sleep(0.05)
        broker._connected = True

    broker._start_agent_locked = fake_start_agent_locked
    try:
        await asyncio.gather(broker.connect(), broker.connect())
        assert starts == 1
        assert broker._connected is True
    finally:
        broker._agent_process = None
        broker._agent_connection = None
        broker._connected = False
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
async def test_isolated_mt5_quote_restarts_agent_once_after_stale_feed():
    broker = MT5Broker(demo_only=True, process_isolated=True)
    broker._connected = True
    broker._agent_process = SimpleNamespace(is_alive=lambda: True)
    calls = 0
    restarts = 0
    now = datetime.now(timezone.utc)

    async def agent_call(method, *args, **kwargs):
        nonlocal calls
        assert method == "get_price"
        calls += 1
        if calls == 1:
            raise BrokerError("MT5 agent get_price failed: MT5 quote is stale (48.0s old; maximum 30.0s)")
        return BrokerPrice("XAUUSD", 3600.0, 3600.2, 0.2, now)

    async def restart_agent(symbol):
        nonlocal restarts
        assert symbol == "XAUUSD"
        restarts += 1
        broker._connected = True
        return True

    broker._agent_call = agent_call
    broker._restart_agent_for_stale_quote = restart_agent
    try:
        quote = await broker.get_price("XAUUSD")
        assert quote.timestamp == now
        assert calls == 2
        assert restarts == 1
        assert broker._agent_stale_recovery_failures == 0
    finally:
        broker._agent_process = None
        broker._executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_isolated_mt5_stale_quote_recovery_obeys_backoff():
    broker = MT5Broker(demo_only=True, process_isolated=True)
    broker._connected = True
    broker._agent_process = SimpleNamespace(is_alive=lambda: True)
    calls = 0
    restarts = 0

    async def agent_call(method, *args, **kwargs):
        nonlocal calls
        if method == "get_terminal_status":
            return {"connected": True}
        calls += 1
        raise BrokerError("MT5 quote is stale (75.0s old; maximum 30.0s)")

    async def restart_agent(symbol):
        nonlocal restarts
        import time
        if time.monotonic() < broker._agent_stale_recovery_retry_after:
            return False
        restarts += 1
        broker._agent_stale_recovery_retry_after = time.monotonic() + 120.0
        return True

    async def restart_bridge_server():
        return False

    broker._agent_call = agent_call
    broker._restart_agent_for_stale_quote = restart_agent
    broker._restart_local_mt5linux_bridge_server = restart_bridge_server
    try:
        with pytest.raises(BrokerError, match="stale"):
            await broker.get_price("XAUUSD")
        assert calls == 2
        assert restarts == 1

        with pytest.raises(BrokerError, match="stale"):
            await broker.get_price("XAUUSD")
        assert calls == 3
        assert restarts == 1
    finally:
        broker._agent_process = None
        broker._executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_isolated_mt5_quote_escalates_to_local_bridge_restart_when_client_restart_is_insufficient():
    broker = MT5Broker(demo_only=True, process_isolated=True)
    broker._connected = True
    broker._agent_process = SimpleNamespace(is_alive=lambda: True)
    calls = 0
    agent_restarts = 0
    bridge_restarts = 0
    now = datetime.now(timezone.utc)

    async def agent_call(method, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise BrokerError("MT5 quote is stale (65.0s old; maximum 30.0s)")
        return BrokerPrice("XAUUSD", 3600.0, 3600.2, 0.2, now)

    async def restart_agent(symbol):
        nonlocal agent_restarts
        agent_restarts += 1
        return True

    async def restart_bridge_server():
        nonlocal bridge_restarts
        bridge_restarts += 1
        return True

    broker._agent_call = agent_call
    broker._restart_agent_for_stale_quote = restart_agent
    broker._restart_local_mt5linux_bridge_server = restart_bridge_server
    try:
        quote = await broker.get_price("XAUUSD")
        assert quote.bid == 3600.0
        assert calls == 3
        assert agent_restarts == 2
        assert bridge_restarts == 1
        assert broker._agent_stale_recovery_failures == 0
    finally:
        broker._agent_process = None
        broker._executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_isolated_mt5_quote_does_not_restart_connected_terminal_when_feed_stays_stale():
    broker = MT5Broker(demo_only=True, process_isolated=True)
    broker._connected = True
    broker._agent_process = SimpleNamespace(is_alive=lambda: True)
    price_calls = 0
    agent_restarts = 0
    bridge_restarts = 0
    stack_restarts = 0

    async def agent_call(method, *args, **kwargs):
        nonlocal price_calls
        if method == "get_terminal_status":
            return {"connected": True}
        price_calls += 1
        raise BrokerError("MT5 quote is stale (90.0s old; maximum 30.0s)")

    async def restart_agent(symbol):
        nonlocal agent_restarts
        agent_restarts += 1
        return True

    async def restart_bridge_server():
        nonlocal bridge_restarts
        bridge_restarts += 1
        return True

    async def restart_managed_stack():
        nonlocal stack_restarts
        stack_restarts += 1
        return True

    broker._agent_call = agent_call
    broker._restart_agent_for_stale_quote = restart_agent
    broker._restart_local_mt5linux_bridge_server = restart_bridge_server
    broker._restart_local_mt5linux_managed_stack = restart_managed_stack
    try:
        with pytest.raises(BrokerError, match="stale"):
            await broker.get_price("XAUUSD")
        assert price_calls == 3
        assert agent_restarts == 2
        assert bridge_restarts == 1
        assert stack_restarts == 0
    finally:
        broker._agent_process = None
        broker._executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_isolated_mt5_quote_restarts_manager_owned_terminal_only_when_terminal_is_disconnected():
    broker = MT5Broker(demo_only=True, process_isolated=True)
    broker._connected = True
    broker._agent_process = SimpleNamespace(is_alive=lambda: True)
    calls = 0
    agent_restarts = 0
    bridge_restarts = 0
    stack_restarts = 0
    now = datetime.now(timezone.utc)

    async def agent_call(method, *args, **kwargs):
        nonlocal calls
        if method == "get_terminal_status":
            return {"connected": False}
        calls += 1
        if calls < 4:
            raise BrokerError("MT5 quote is stale (80.0s old; maximum 30.0s)")
        return BrokerPrice("XAUUSD", 3600.0, 3600.2, 0.2, now)

    async def restart_agent(symbol):
        nonlocal agent_restarts
        agent_restarts += 1
        return True

    async def restart_bridge_server():
        nonlocal bridge_restarts
        bridge_restarts += 1
        return True

    async def restart_managed_stack():
        nonlocal stack_restarts
        stack_restarts += 1
        return True

    broker._agent_call = agent_call
    broker._restart_agent_for_stale_quote = restart_agent
    broker._restart_local_mt5linux_bridge_server = restart_bridge_server
    broker._restart_local_mt5linux_managed_stack = restart_managed_stack
    try:
        quote = await broker.get_price("XAUUSD")
        assert quote.bid == 3600.0
        assert calls == 4
        assert agent_restarts == 3
        assert bridge_restarts == 1
        assert stack_restarts == 1
    finally:
        broker._agent_process = None
        broker._executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_concurrent_stale_quote_recovery_requests_coalesce_into_one_worker_restart():
    broker = MT5Broker(demo_only=True, process_isolated=True)
    restarts = 0

    def terminate_agent():
        broker._connected = False
        broker._agent_process = None
        broker._agent_connection = None

    async def start_agent_locked():
        nonlocal restarts
        restarts += 1
        broker._connected = True
        broker._agent_process = SimpleNamespace(is_alive=lambda: True)

    broker._terminate_agent = terminate_agent
    broker._start_agent_locked = start_agent_locked
    try:
        assert await broker._restart_agent_for_stale_quote("XAUUSD") is True
        # A concurrent caller that observed the same stale tick must not restart
        # the newly-created worker again within the coalescing window.
        assert await broker._restart_agent_for_stale_quote("XAUUSD") is False
        assert restarts == 1
    finally:
        broker._agent_process = None
        broker._executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_isolated_mt5_quote_reconnects_after_rpc_worker_loss():
    broker = MT5Broker(demo_only=True, process_isolated=True)
    broker._connected = False
    broker._agent_process = None
    connects = 0
    calls = 0
    now = datetime.now(timezone.utc)

    async def connect():
        nonlocal connects
        connects += 1
        broker._connected = True
        broker._agent_process = SimpleNamespace(is_alive=lambda: True)

    async def agent_call(method, *args, **kwargs):
        nonlocal calls
        calls += 1
        return BrokerPrice("XAUUSD", 3600.0, 3600.2, 0.2, now)

    broker.connect = connect
    broker._agent_call = agent_call
    try:
        quote = await broker.get_price("XAUUSD")
        assert quote.bid == 3600.0
        assert connects == 1
        assert calls == 1
    finally:
        broker._agent_process = None
        broker._executor.shutdown(wait=True)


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




@pytest.mark.asyncio
async def test_mt5_broker_preserves_partial_market_fill_volume_and_position_ticket(monkeypatch):
    fake = MagicMock()
    fake.ORDER_TYPE_BUY = 0
    fake.ORDER_FILLING_IOC = 1
    fake.TRADE_ACTION_DEAL = 1
    fake.ORDER_TIME_GTC = 0
    fake.TRADE_RETCODE_DONE = 10009
    fake.TRADE_RETCODE_DONE_PARTIAL = 10010
    fake.TRADE_RETCODE_REQUOTE = 10004
    fake.TRADE_RETCODE_PRICE_CHANGED = 10020
    fake.TRADE_RETCODE_CLIENT_DISABLES_AT = 10027
    fake.symbol_info.return_value = SimpleNamespace(
        digits=2, point=0.01, volume_step=0.01, volume_min=0.01,
        volume_max=100.0, filling_mode=2,
    )
    fake.symbol_select.return_value = True
    fake.terminal_info.return_value = SimpleNamespace(
        connected=True, trade_allowed=True, tradeapi_disabled=False,
    )
    fake.symbol_info_tick.return_value = SimpleNamespace(
        bid=2650.00, ask=2650.20,
        time=int(datetime.now(timezone.utc).timestamp()),
    )
    fake.order_send.return_value = SimpleNamespace(
        retcode=10010, volume=0.04, price=2650.20, order=101, deal=202,
        position=303, comment="partial",
    )
    settings = Settings(_env_file=None, broker_type="mt5_demo")
    monkeypatch.setattr("gie.trading.broker.get_settings", lambda: settings)
    broker = MT5Broker(demo_only=True, process_isolated=False)
    broker._mt5 = fake
    broker._connected = True
    try:
        order = await broker.place_order("XAUUSD", TradeDirection.BUY,
            0.10, stop_loss=2640.0, take_profit=2675.0, expected_price=2650.20)
        assert order.state == "partial"
        assert order.volume == pytest.approx(0.04)
        assert order.ticket == 101
        assert order.position_ticket == 303
        assert fake.order_send.call_count == 1
    finally:
        broker._executor.shutdown(wait=True)


def test_mt5linux_conversion_helper_is_installed_and_probed_inside_server_globals():
    class FakeConnection:
        def __init__(self):
            self.executed = None
            self.evaluated = None

        def execute(self, code):
            self.executed = code

        def eval(self, expression):
            self.evaluated = expression
            return {"__bullionyx_probe__": [1, 2, {"ok": True}]}

    connection = FakeConnection()
    mt5_bridge._install_conversion_helper(
        connection,
        "def _mt5linux_to_plain(obj): return obj",
        lambda value: value,
    )

    assert connection.executed is not None
    assert "globals(), globals()" in connection.executed
    assert "_mt5linux_to_plain" in connection.executed
    assert connection.evaluated == (
        "_mt5linux_to_plain({'__bullionyx_probe__': [1, 2, {'ok': True}]})"
    )


def test_mt5_bridge_binds_server_to_loopback_and_verifies_helper(monkeypatch, tmp_path):
    terminal = tmp_path / "terminal64.exe"
    server = tmp_path / "mt5server.exe"
    server.write_bytes(b"MZ" + (b"0" * 32))
    state_dir = tmp_path / "state"
    terminal_log = tmp_path / "logs" / "mt5-terminal.log"
    bridge_log = state_dir / "mt5server.log"
    terminal_pid_file = state_dir / "mt5terminal.pid"
    bridge_pid_file = state_dir / "mt5server.pid"

    monkeypatch.setattr(mt5_bridge.shutil, "which", lambda name: "/usr/bin/wine")
    monkeypatch.setattr(mt5_bridge, "locate_terminal", lambda: terminal)
    monkeypatch.setattr(mt5_bridge, "process_running", lambda fragment: False)
    monkeypatch.setattr(mt5_bridge, "SERVER_EXE", server)
    monkeypatch.setattr(mt5_bridge, "STATE_DIR", state_dir)
    monkeypatch.setattr(mt5_bridge, "TERMINAL_LOG_FILE", terminal_log)
    monkeypatch.setattr(mt5_bridge, "LOG_FILE", bridge_log)
    monkeypatch.setattr(mt5_bridge, "TERMINAL_PID_FILE", terminal_pid_file)
    monkeypatch.setattr(mt5_bridge, "PID_FILE", bridge_pid_file)

    port_checks = iter((False, True))
    monkeypatch.setattr(mt5_bridge, "port_open", lambda: next(port_checks, True))
    verified = []
    monkeypatch.setattr(mt5_bridge, "_verify_rpyc_server", lambda: verified.append(True))

    commands = []

    class FakeProcess:
        def __init__(self, command, **kwargs):
            commands.append((command, kwargs))
            self.pid = 1000 + len(commands)

        def poll(self):
            return None

    monkeypatch.setattr(mt5_bridge.subprocess, "Popen", FakeProcess)

    mt5_bridge.start()

    bridge_command = commands[1][0]
    assert bridge_command[bridge_command.index("--host") + 1] == "127.0.0.1"
    assert bridge_command[bridge_command.index("--port") + 1] == str(mt5_bridge.PORT)
    assert verified == [True]
    assert bridge_pid_file.read_text(encoding="ascii") == "1002"


@pytest.mark.parametrize(
    ("direction", "expected", "live", "expected_points"),
    [
        (TradeDirection.BUY, 3600.00, 3600.20, 20.0),
        (TradeDirection.BUY, 3600.20, 3600.00, 0.0),
        (TradeDirection.SELL, 3600.00, 3599.80, 20.0),
        (TradeDirection.SELL, 3599.80, 3600.00, 0.0),
    ],
)
def test_adverse_slippage_counts_only_price_movement_against_the_order(
    direction, expected, live, expected_points
):
    assert adverse_slippage_points(direction, expected, live, 0.01) == expected_points


@pytest.mark.asyncio
async def test_mt5_market_order_allows_price_improvement_but_rejects_adverse_slippage(monkeypatch):
    fake = MagicMock()
    fake.ORDER_TYPE_BUY = 0
    fake.ORDER_FILLING_IOC = 1
    fake.TRADE_ACTION_DEAL = 1
    fake.ORDER_TIME_GTC = 0
    fake.TRADE_RETCODE_DONE = 10009
    fake.TRADE_RETCODE_DONE_PARTIAL = 10010
    fake.TRADE_RETCODE_REQUOTE = 10004
    fake.TRADE_RETCODE_PRICE_CHANGED = 10020
    fake.TRADE_RETCODE_CLIENT_DISABLES_AT = 10027
    fake.symbol_info.return_value = SimpleNamespace(
        digits=2, point=0.01, volume_step=0.01, volume_min=0.01,
        volume_max=100.0, filling_mode=2,
    )
    fake.symbol_select.return_value = True
    fake.terminal_info.return_value = SimpleNamespace(
        connected=True, trade_allowed=True, tradeapi_disabled=False,
    )
    fake.symbol_info_tick.return_value = SimpleNamespace(
        bid=2650.00, ask=2650.20,
        time=int(datetime.now(timezone.utc).timestamp()),
    )
    fake.order_send.return_value = SimpleNamespace(
        retcode=10009, volume=0.10, price=2650.20, order=501, deal=502,
        position=503, comment="filled",
    )
    settings = Settings(_env_file=None, broker_type="mt5_demo", max_slippage_points=10.0)
    monkeypatch.setattr("gie.trading.broker.get_settings", lambda: settings)
    broker = MT5Broker(demo_only=True, process_isolated=False)
    broker._mt5 = fake
    broker._connected = True
    try:
        # BUY filled below its expected price: favourable improvement, not slippage.
        order = await broker.place_order(
            "XAUUSD", TradeDirection.BUY, 0.10,
            stop_loss=2640.0, take_profit=2675.0, expected_price=2650.80,
        )
        assert order.ticket == 501
        assert fake.order_send.call_count == 1

        # BUY ask is 40 points above expectation: adverse and blocked pre-send.
        with pytest.raises(BrokerOrderNotExecuted, match="adverse points"):
            await broker.place_order(
                "XAUUSD", TradeDirection.BUY, 0.10,
                stop_loss=2640.0, take_profit=2675.0, expected_price=2649.80,
            )
        assert fake.order_send.call_count == 1
    finally:
        broker._executor.shutdown(wait=True)
