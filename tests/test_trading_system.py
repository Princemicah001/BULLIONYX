from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from gie.config import Settings, apply_autonomous_demo_profile
from gie.trading.backtest import BacktestEngine
from gie.trading.broker import (
    BrokerError,
    MT5Broker,
    MockBroker,
    create_broker,
    mt5_server_time_to_utc,
    normalize_volume,
)
from gie.trading.dashboard import dashboard_app, reset_dashboard_state
from gie.trading.decision import DecisionEngine
from gie.trading.execution import ExecutionEngine
from gie.trading.journal import TradeJournal, compute_metrics_from_records
from gie.trading.risk import RiskEngine
from gie.trading.runner import AutonomousTrader
from gie.trading.strategy import (
    StrategyConfig,
    StrategyEngine,
    _rsi,
    make_scalp_config,
    make_setup_config,
)
from gie.trading.types import (
    BrokerAccount,
    BrokerPosition,
    BrokerPrice,
    Candle,
    InstrumentSpec,
    SetupType,
    TradeDirection,
    TradeProposal,
    TradeRecord,
    TradeStatus,
)


def _make_settings(**overrides) -> Settings:
    defaults = dict(
        _env_file=None,
        ai_trader_enabled=False,  # isolate legacy deterministic strategy tests
        broker_type="mock",
        mt5_symbol="XAUUSD",
        journal_backend="sqlite",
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
        mandatory_stop_loss=True,
        require_human_approval=True,
        emergency_shutdown=False,
        allow_live_trading=False,
        scalp_cooldown_seconds=0,
        setup_cooldown_seconds=0,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _make_trend_candles(count: int = 160, direction: str = "up", tf_minutes: int = 15, base: float = 2650.0, hour_utc: int = 13) -> list[Candle]:
    start = datetime(2026, 6, 10, hour_utc, 0, tzinfo=timezone.utc) - timedelta(minutes=tf_minutes * count)
    candles: list[Candle] = []
    price = base
    step = 0.65 if direction == "up" else (-0.65 if direction == "down" else 0.0)
    for i in range(count):
        if direction == "chop":
            delta = 1.2 if i % 2 == 0 else -1.2
        else:
            # Wave with strong directional bias + occasional pullbacks
            wave = math.sin(i * 0.7) * 0.45
            delta = step + wave
        o = round(price, 2)
        c = round(price + delta, 2)
        h = round(max(o, c) + 0.35, 2)
        l = round(min(o, c) - 0.35, 2)
        candles.append(Candle(timestamp=start + timedelta(minutes=tf_minutes * i), open=o, high=h, low=l, close=c, volume=200.0))
        price = c
    return candles


def _make_account(equity: float = 10000.0, leverage: int = 100, trade_allowed: bool = True) -> BrokerAccount:
    return BrokerAccount(
        login=123456,
        balance=equity,
        equity=equity,
        margin=0.0,
        free_margin=equity,
        leverage=leverage,
        trade_allowed=trade_allowed,
    )


def _make_proposal(
    direction: TradeDirection = TradeDirection.BUY,
    entry: float = 2650.0,
    sl: float | None = 2640.0,
    tp: float | None = 2670.0,
    lots: float = 0.10,
    risk_usd: float = 100.0,
    rr: float = 2.0,
    setup_type: SetupType = SetupType.SETUP,
    slippage_points: float = 0.0,
) -> TradeProposal:
    return TradeProposal(
        proposal_id="prop-test1234",
        symbol="XAUUSD",
        direction=direction,
        entry_price=entry,
        stop_loss=sl,
        take_profit=tp,
        position_size_lots=lots,
        risk_amount_usd=risk_usd,
        risk_reward_ratio=rr,
        confidence=0.8,
        reasoning="unit test",
        setup_type=setup_type,
        slippage_points=slippage_points,
    )


def test_fresh_degraded_mt5_history_does_not_block_new_demo_entries(tmp_path):
    settings = _make_settings(
        broker_type="mt5_demo",
        mt5_server="MetaQuotes-Demo",
        mt5_sync_interval_seconds=15.0,
    )
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "degraded-history-does-not-freeze-execution.db",
    )
    journal.set_state("mt5_sync_status", {
        "status": "degraded",
        "last_success_at": datetime.now(timezone.utc).isoformat(),
        "open_positions": 0,
        "open_position_ids": [],
        "positions_missing_history": ["tr-old-unmatched-record"],
    })

    engine = object.__new__(ExecutionEngine)
    engine.settings = settings
    engine.broker = object.__new__(MT5Broker)
    engine.journal = journal

    assert engine._mt5_sync_block_reason() is None


def test_mt5_demo_execution_still_requires_a_recent_history_sync(tmp_path):
    settings = _make_settings(
        broker_type="mt5_demo",
        mt5_server="MetaQuotes-Demo",
        mt5_sync_interval_seconds=15.0,
    )
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "stale-history-still-blocks-execution.db",
    )
    engine = object.__new__(ExecutionEngine)
    engine.settings = settings
    engine.broker = object.__new__(MT5Broker)
    engine.journal = journal

    assert "has not completed" in engine._mt5_sync_block_reason()

    journal.set_state("mt5_sync_status", {
        "status": "degraded",
        "last_success_at": (
            datetime.now(timezone.utc) - timedelta(minutes=3)
        ).isoformat(),
        "positions_missing_history": ["tr-old-unmatched-record"],
    })
    assert "stale" in engine._mt5_sync_block_reason()


# ---------------------------------------------------------------------------
# Types & Broker tests
# ---------------------------------------------------------------------------


def test_mt5_server_time_converts_to_utc_with_explicit_offset():
    raw_server_time = datetime(2026, 12, 22, 20, 24, 36, tzinfo=timezone.utc).timestamp()
    assert mt5_server_time_to_utc(raw_server_time, 2.0) == datetime(
        2026, 12, 22, 18, 24, 36, tzinfo=timezone.utc
    )
    assert mt5_server_time_to_utc(raw_server_time, 0.0) == datetime(
        2026, 12, 22, 20, 24, 36, tzinfo=timezone.utc
    )
    with pytest.raises(ValueError, match="between -14 and \\+14"):
        mt5_server_time_to_utc(raw_server_time, 15.0)


def test_broker_price_spread_units():
    px = BrokerPrice(symbol="XAUUSD", bid=2650.00, ask=2650.25, spread=0.25, timestamp=datetime.now(timezone.utc), point=0.01)
    assert px.spread_price == 0.25
    assert px.spread_points == 25.0
    assert px.mid == 2650.125
    assert not px.is_stale(30.0)
    old = BrokerPrice(symbol="XAUUSD", bid=2650.0, ask=2650.25, spread=0.25, timestamp=datetime.now(timezone.utc) - timedelta(seconds=60), point=0.01)
    assert old.is_stale(30.0)


def test_normalize_volume():
    spec = InstrumentSpec(symbol="XAUUSD", min_lot=0.01, max_lot=10.0, lot_step=0.01)
    assert normalize_volume(0.059, spec) == 0.05
    assert normalize_volume(0.004, spec) == 0.0
    assert normalize_volume(25.0, spec) == 10.0


@pytest.mark.asyncio
async def test_mock_broker_account_no_drift_and_sl_tp_trigger():
    broker = MockBroker(base_price=2650.0, spread_price=0.20, initial_balance=10000.0)
    await broker.connect()
    p1 = await broker.get_price("XAUUSD")
    await broker.get_account()
    p2 = await broker.get_price("XAUUSD")
    assert p1.bid == p2.bid and p1.ask == p2.ask

    order = await broker.place_order("XAUUSD", TradeDirection.BUY, 0.10, stop_loss=2645.0, take_profit=2660.0)
    assert order.state == "filled"
    # Filled market orders must NOT show up as pending orders
    assert await broker.get_orders("XAUUSD") == []
    assert len(await broker.get_positions("XAUUSD")) == 1

    # Hit TP
    broker.set_price(2661.0)
    assert await broker.get_positions("XAUUSD") == []
    deals = await broker.get_history_deals(datetime.now(timezone.utc) - timedelta(hours=1))
    out_deals = [d for d in deals if d.entry == "out"]
    assert len(out_deals) == 1
    assert out_deals[0].reason == "take_profit"
    assert out_deals[0].profit > 0
    acc = await broker.get_account()
    assert acc.balance > 10000.0


def test_create_broker_passes_mt5_server_time_offset(monkeypatch):
    settings = _make_settings(mt5_server_utc_offset_hours=2.0)
    monkeypatch.setattr("gie.trading.broker.get_settings", lambda: settings)
    broker = create_broker("mt5_demo", symbol="XAUUSD")
    assert isinstance(broker, MT5Broker)
    assert broker.server_utc_offset_hours == 2.0


def test_create_broker_blocks_mt5_live_by_default(monkeypatch):
    monkeypatch.setattr("gie.trading.broker.get_settings", lambda: _make_settings(broker_type="mt5_live", allow_live_trading=False))
    with pytest.raises(BrokerError, match="ALLOW_LIVE_TRADING"):
        create_broker("mt5_live")


@pytest.mark.asyncio
async def test_mt5_broker_refuses_real_account_in_demo_mode(monkeypatch):
    fake_mt5 = MagicMock()
    fake_mt5.ACCOUNT_TRADE_MODE_DEMO = 0
    fake_mt5.initialize.return_value = True
    fake_mt5.account_info.return_value = SimpleNamespace(
        login=999, server="Exness-Real", trade_mode=2, balance=1000.0, equity=1000.0,
        margin=0.0, margin_free=1000.0, currency="USD", leverage=100, trade_allowed=True,
    )
    broker = MT5Broker(symbol="XAUUSD", login="999", password="pw", server="Exness-Real", demo_only=True)
    monkeypatch.setitem(__import__("sys").modules, "MetaTrader5", fake_mt5)
    monkeypatch.setitem(__import__("sys").modules, "mt5linux", None)
    monkeypatch.setitem(__import__("sys").modules, "metatraderx", None)
    with pytest.raises(BrokerError, match="SAFETY BLOCK"):
        await broker.connect()
    fake_mt5.shutdown.assert_called_once()


@pytest.mark.asyncio
async def test_mt5_broker_symbol_resolution_positions_and_modify(monkeypatch):
    fake_mt5 = MagicMock()
    fake_mt5.ACCOUNT_TRADE_MODE_DEMO = 0
    fake_mt5.ORDER_TYPE_BUY = 0
    fake_mt5.ORDER_FILLING_IOC = 1
    fake_mt5.ORDER_FILLING_FOK = 0
    fake_mt5.ORDER_FILLING_RETURN = 2
    fake_mt5.TRADE_ACTION_SLTP = 6
    fake_mt5.TRADE_RETCODE_DONE = 10009
    fake_mt5.initialize.return_value = True
    fake_mt5.account_info.return_value = SimpleNamespace(
        login=123, server="Exness-MT5Demo7", trade_mode=0, balance=10000.0, equity=10000.0,
        margin=0.0, margin_free=10000.0, currency="USD", leverage=100, trade_allowed=True,
    )
    sym_info = SimpleNamespace(
        digits=2, point=0.01, trade_tick_size=0.01, trade_tick_value=1.0,
        trade_contract_size=100.0, volume_min=0.01, volume_max=500.0, volume_step=0.01,
        filling_mode=2, swap_long=0.0, swap_short=0.0, currency_margin="USD", trade_mode=4,
    )
    fake_mt5.symbol_info.side_effect = lambda s: sym_info if s == "XAUUSDm" else None
    fake_mt5.symbol_select.return_value = True
    pos_obj = SimpleNamespace(
        ticket=777, symbol="XAUUSDm", type=0, volume=0.05, price_open=2650.0,
        sl=2640.0, tp=2670.0, price_current=2655.0, profit=25.0, swap=0.0,
        comment="BYX", magic=202601, time=1700000000,
    )
    fake_mt5.positions_get.return_value = [pos_obj]
    fake_mt5.order_send.return_value = SimpleNamespace(retcode=10009, comment="done")

    broker = MT5Broker(symbol="XAUUSD", login="123", password="pw", server="Exness-MT5Demo7", demo_only=True)
    monkeypatch.setitem(__import__("sys").modules, "MetaTrader5", fake_mt5)
    monkeypatch.setitem(__import__("sys").modules, "mt5linux", None)
    monkeypatch.setitem(__import__("sys").modules, "metatraderx", None)
    await broker.connect()
    assert await broker.resolve_symbol("XAUUSD") == "XAUUSDm"

    # positions_get(None) calls with no symbol kwarg (no "*" bug)
    fake_mt5.positions_get.reset_mock()
    res = await broker.get_positions(None)
    assert len(res) == 1
    fake_mt5.positions_get.assert_called_once_with()

    # modify_position preserves existing TP when only SL is passed
    await broker.modify_position(777, stop_loss=2650.5)
    req = fake_mt5.order_send.call_args[0][0]
    assert req["sl"] == 2650.5
    assert req["tp"] == 2670.0
    assert req["symbol"] == "XAUUSDm"
    await broker.disconnect()


# ---------------------------------------------------------------------------
# Strategy tests (SETUP & SCALP)
# ---------------------------------------------------------------------------


def test_rsi_pure_gains_is_100():
    vals = [float(100 + i) for i in range(30)]
    res = _rsi(vals, 14)
    assert res[-1] == 100.0


def test_strategy_setup_directional_signals():
    eng = StrategyEngine(make_setup_config(symbol="XAUUSD", entry_timeframe="M15", trend_timeframes=["H1"]))
    up_bars = _make_trend_candles(160, "up", 15, hour_utc=13)
    up_htf = _make_trend_candles(100, "up", 60, hour_utc=13)
    sig_buy = eng.analyze_candles(up_bars, trend_candles={"H1": up_htf}, spread_points=20.0)
    assert sig_buy.direction == TradeDirection.BUY
    assert sig_buy.stop_loss < sig_buy.entry_price < sig_buy.take_profit
    assert sig_buy.invalidation

    dn_bars = _make_trend_candles(160, "down", 15, hour_utc=13)
    dn_htf = _make_trend_candles(100, "down", 60, hour_utc=13)
    sig_sell = eng.analyze_candles(dn_bars, trend_candles={"H1": dn_htf}, spread_points=20.0)
    assert sig_sell.direction == TradeDirection.SELL
    assert sig_sell.take_profit < sig_sell.entry_price < sig_sell.stop_loss

    chop_bars = _make_trend_candles(160, "chop", 15, hour_utc=13)
    sig_flat = eng.analyze_candles(chop_bars, spread_points=20.0)
    assert sig_flat.direction == TradeDirection.NO_TRADE


def test_strategy_scalp_spread_and_session_gates():
    cfg = make_scalp_config(symbol="XAUUSD", entry_timeframe="M5", trend_timeframes=["M15"])
    cfg.max_scalp_spread_points = 30.0
    eng = StrategyEngine(cfg)
    bars = _make_trend_candles(120, "up", 5, hour_utc=13)

    wide = eng.analyze_candles(bars, spread_points=45.0)
    assert wide.direction == TradeDirection.NO_TRADE
    assert "spread" in wide.reasoning.lower()

    rollover_bars = _make_trend_candles(120, "up", 5, hour_utc=22)
    ro = eng.analyze_candles(rollover_bars, spread_points=15.0)
    assert ro.direction == TradeDirection.NO_TRADE
    assert "rollover" in ro.reasoning.lower()

    ok = eng.analyze_candles(bars, spread_points=15.0)
    assert ok.setup_type == SetupType.SCALP
    assert ok.direction == TradeDirection.BUY
    assert ok.stop_loss is not None and ok.take_profit is not None


# ---------------------------------------------------------------------------
# Risk Engine tests
# ---------------------------------------------------------------------------


def test_risk_engine_margin_exposure_and_hard_rejections():
    risk = RiskEngine(_make_settings())
    acc = _make_account(equity=10000.0, leverage=100)

    # Regression: 0.05 lot XAUUSD on $10k @ 1:100 uses ~$132.50 margin (1.3%), must PASS
    ok_prop = _make_proposal(entry=2650.0, sl=2640.0, tp=2670.0, lots=0.05, risk_usd=50.0, rr=2.0)
    res_ok = risk.check_proposal(ok_prop, acc, spread_points=20.0)
    assert res_ok.passed, res_ok.violations

    # Inverted SL on BUY must FAIL
    bad_sl = _make_proposal(direction=TradeDirection.BUY, entry=2650.0, sl=2655.0, tp=2670.0, lots=0.05)
    assert not risk.check_proposal(bad_sl, acc).passed

    # Caller cannot spoof risk_amount_usd or RR
    spoof = _make_proposal(entry=2650.0, sl=2640.0, tp=2655.0, lots=0.50, risk_usd=10.0, rr=5.0)
    res_spoof = risk.check_proposal(spoof, acc)
    assert not res_spoof.passed
    assert any("risk" in v.lower() or "reward" in v.lower() for v in res_spoof.violations)

    # Negative daily_loss_usd normalized properly
    assert not risk.check_proposal(ok_prop, acc, daily_loss_usd=-500.0).passed

    # Drawdown limit blocks trading
    assert not risk.check_proposal(ok_prop, acc, peak_equity=12000.0).passed

    # Tighter scalp spread cap
    scalp_prop = _make_proposal(entry=2650.0, sl=2640.0, tp=2670.0, lots=0.05, setup_type=SetupType.SCALP)
    assert not risk.check_proposal(scalp_prop, acc, spread_points=40.0).passed
    assert risk.check_proposal(ok_prop, acc, spread_points=40.0).passed

    # Slippage gate
    slip_prop = _make_proposal(entry=2650.0, sl=2640.0, tp=2670.0, lots=0.05, slippage_points=15.0)
    assert not risk.check_proposal(slip_prop, acc).passed

    # Emergency shutdown
    ks = RiskEngine(_make_settings(emergency_shutdown=True))
    assert not ks.check_proposal(ok_prop, acc).passed


# ---------------------------------------------------------------------------
# Journal, Decision, Execution, Runner tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_journal_sqlite_proposals_metrics_and_json_safety(tmp_path, monkeypatch):
    monkeypatch.setattr("gie.trading.journal.get_settings", lambda: _make_settings())
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "j.db")
    prop = _make_proposal(lots=0.05, risk_usd=50.0)
    journal.save_proposal(prop)
    loaded = journal.get_proposal(prop.proposal_id)
    assert loaded is not None and loaded.position_size_lots == 0.05

    now = datetime.now(timezone.utc)
    await journal.write(TradeRecord(
        trade_id="t1", symbol="XAUUSD", direction=TradeDirection.BUY,
        entry_price=2650.0, stop_loss=2640.0, take_profit=2670.0, close_price=2665.0,
        position_size_lots=0.10, pnl_usd=150.0, status=TradeStatus.CLOSED,
        created_at=now - timedelta(hours=2), closed_at=now - timedelta(hours=1),
        metadata={"market_condition": "trending", "setup_type": "setup"},
    ))
    await journal.write(TradeRecord(
        trade_id="t2", symbol="XAUUSD", direction=TradeDirection.SELL,
        entry_price=2660.0, stop_loss=2670.0, take_profit=2640.0, close_price=2665.0,
        position_size_lots=0.10, pnl_usd=-50.0, status=TradeStatus.CLOSED,
        created_at=now - timedelta(minutes=30), closed_at=now - timedelta(minutes=10),
        metadata={"market_condition": "ranging", "setup_type": "scalp"},
    ))
    metrics = await journal.compute_metrics(initial_equity=10000.0)
    assert metrics.total_trades == 2
    assert metrics.total_pnl_usd == 100.0
    assert metrics.max_drawdown_usd == 50.0
    assert metrics.max_drawdown_pct < 1.0  # Real % not USD!
    assert "trending" in metrics.trades_by_condition
    # Strict JSON check
    encoded = json.dumps(metrics.to_dict(), allow_nan=False)
    assert "Infinity" not in encoded


@pytest.mark.asyncio
async def test_decision_exact_lot_sizing_and_execution_lifecycle(tmp_path):
    settings = _make_settings(require_human_approval=False)
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "exec.db")
    broker = MockBroker(base_price=2650.0, spread_price=0.20, initial_balance=10000.0)
    broker.inject_candles("M15", _make_trend_candles(150, "up", 15, hour_utc=13))
    broker.inject_candles("H1", _make_trend_candles(100, "up", 60, hour_utc=13))
    broker.inject_candles("H4", _make_trend_candles(100, "up", 240, hour_utc=13))

    decision = DecisionEngine(broker=broker, journal=journal, settings=settings)
    proposal = await decision.evaluate_market(setup_type=SetupType.SETUP, persist=True)
    assert proposal.direction == TradeDirection.BUY
    assert proposal.status == TradeStatus.PENDING_APPROVAL
    # Risk cap is $100 (1% of $10k) -- lot sizing must NOT round to 100 lots!
    assert 0.01 <= proposal.position_size_lots <= 2.0
    assert proposal.risk_amount_usd <= 100.01

    exec_engine = ExecutionEngine(broker=broker, journal=journal, settings=settings)
    approved = exec_engine.approve_proposal(proposal.proposal_id, approved_by="tester")
    assert approved is not None and approved.status == TradeStatus.APPROVED

    await broker.connect()
    rec = await exec_engine.execute_proposal(approved)
    assert rec.status == TradeStatus.OPEN
    assert rec.broker_position_ticket is not None

    # Move price past +1R but below TP to trigger breakeven/trailing SL update
    init_risk = abs(rec.entry_price - rec.stop_loss)
    broker.set_price(rec.entry_price + init_risk * 1.25)
    await exec_engine.monitor_positions()
    pos_list = await broker.get_positions("XAUUSD")
    assert len(pos_list) == 1
    assert pos_list[0].sl is not None and pos_list[0].sl > rec.entry_price

    # Close by hitting TP. The monitor does not infer closure from a missing
    # position; the read-only history synchronizer requires broker exit-deal
    # evidence before updating the durable journal.
    broker.set_price(rec.take_profit + 5.0)
    from gie.trading.mt5_sync import MT5TradeSynchronizer
    sync_status = await MT5TradeSynchronizer(
        broker=broker,
        journal=journal,
        settings=settings,
    ).sync_once()
    assert sync_status["status"] == "healthy"
    reconciled = await journal.get_by_id(rec.trade_id)
    assert reconciled is not None
    assert reconciled.status == TradeStatus.CLOSED
    assert reconciled.close_price is not None
    assert reconciled.pnl_usd is not None and reconciled.pnl_usd > 0


@pytest.mark.asyncio
async def test_autonomous_runner_executes_setup_and_scalp_and_respects_kill_switch(tmp_path):
    settings = _make_settings(
        require_human_approval=False,
        max_simultaneous_positions=3,
        max_positions_per_symbol=2,
        data_dir=tmp_path / "runner-data",
    )
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "run.db")
    broker = MockBroker(base_price=2650.0, spread_price=0.15, initial_balance=10000.0)
    broker.inject_candles("M5", _make_trend_candles(120, "up", 5, hour_utc=13))
    broker.inject_candles("M15", _make_trend_candles(140, "up", 15, hour_utc=13))
    broker.inject_candles("H1", _make_trend_candles(100, "up", 60, hour_utc=13))
    broker.inject_candles("H4", _make_trend_candles(100, "up", 240, hour_utc=13))

    runner = AutonomousTrader(broker=broker, journal=journal, mode="both", poll_seconds=0.5, auto_execute=True, settings=settings)
    results = await runner.run_forever(max_cycles=1)
    assert len(results) == 1
    assert runner.status.trades_executed >= 1

    # Activate kill switch -> next cycle halts
    journal.set_state("emergency_shutdown", True)
    halted = await runner.run_cycle()
    assert halted["status"] == "halted"


# ---------------------------------------------------------------------------
# Backtester, OOS & Walk-Forward tests
# ---------------------------------------------------------------------------


def test_backtest_oos_and_walk_forward_setup_and_scalp():
    bars = _make_trend_candles(320, "up", 15, hour_utc=13)
    bt = BacktestEngine(symbol="XAUUSD", timeframe="M15", setup_type="setup", initial_equity=10000.0, spread_points=20.0)
    metrics = bt.run(candles=bars)
    assert metrics.total_trades >= 1
    assert metrics.average_rr_ratio > 0
    assert json.dumps(metrics.to_dict(), allow_nan=False)

    oos = bt.run_out_of_sample(candles=bars, train_ratio=0.6)
    assert "in_sample" in oos and "out_of_sample" in oos

    wf = bt.run_walk_forward(candles=bars, windows=3)
    assert len(wf["windows"]) >= 2
    assert "aggregate_oos" in wf

    scalp_bars = _make_trend_candles(240, "up", 5, hour_utc=13)
    bt_scalp = BacktestEngine(symbol="XAUUSD", timeframe="M5", setup_type="scalp", initial_equity=10000.0, spread_points=15.0)
    sc_metrics = bt_scalp.run(candles=scalp_bars)
    assert sc_metrics.metadata["setup_type"] == "scalp"


# ---------------------------------------------------------------------------
# Dashboard API end-to-end tests
# ---------------------------------------------------------------------------


def test_dashboard_api_full_lifecycle(tmp_path, monkeypatch, request):
    # This integration test intentionally injects MockBroker. Isolate it from
    # a developer's local .env, which may correctly select a real MT5 demo account.
    monkeypatch.setenv("BROKER_TYPE", "mock")
    monkeypatch.setenv("AI_TRADER_ENABLED", "false")
    monkeypatch.setenv("API_AUTH_TOKEN", "unit-test-admin-token")
    from gie.config import get_settings
    get_settings.cache_clear()
    request.addfinalizer(get_settings.cache_clear)

    broker = MockBroker(base_price=2650.0, spread_price=0.20, initial_balance=10000.0)
    broker.inject_candles("M15", _make_trend_candles(140, "up", 15, hour_utc=13))
    broker.inject_candles("H1", _make_trend_candles(100, "up", 60, hour_utc=13))
    broker.inject_candles("H4", _make_trend_candles(100, "up", 240, hour_utc=13))
    broker.inject_candles("M5", _make_trend_candles(120, "up", 5, hour_utc=13))
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "dash.db")
    reset_dashboard_state(broker=broker, journal=journal)

    client = TestClient(
        dashboard_app,
        headers={"Authorization": "Bearer unit-test-admin-token"},
    )
    assert client.get("/health").status_code == 200
    assert client.get("/api/v1/account").status_code == 200
    px = client.get("/api/v1/price").json()
    assert px["spread_points"] == 20.0
    candles = client.get("/api/v1/candles?timeframe=M15&count=50").json()
    assert len(candles["candles"]) == 50

    prop = client.get("/api/v1/evaluate?setup_type=setup").json()
    pid = prop["proposal_id"]
    assert prop["direction"] == "buy"
    assert prop["status"] == "pending_approval"

    # Executing unapproved proposal must return 409
    assert client.post("/api/v1/execute", json={"proposal_id": pid}).status_code == 409

    # Approve and execute exact proposal
    appr = client.post("/api/v1/approve", json={"proposal_id": pid, "approved_by": "qa"})
    assert appr.status_code == 200 and appr.json()["status"] == "approved"

    ex = client.post("/api/v1/execute", json={"proposal_id": pid})
    assert ex.status_code == 200 and ex.json()["status"] == "open"

    # Journal & performance reflect trade
    assert len(client.get("/api/v1/journal").json()) >= 1
    assert client.get("/api/v1/performance").status_code == 200

    # Backtest endpoint
    bt = client.post("/api/v1/backtest", json={"timeframe": "M15", "setup_type": "setup", "walk_forward": True})
    assert bt.status_code == 200 and "walk_forward" in bt.json()

    # Kill switch toggle
    ks = client.post("/api/v1/kill-switch", json={"enabled": True})
    assert ks.status_code == 200 and ks.json()["emergency_shutdown"] is True
    assert client.get("/health").json()["emergency_shutdown"] is True

    # Clear kill switch & test runner/cycle + monitor endpoints
    client.post("/api/v1/kill-switch", json={"enabled": False})
    cyc = client.post("/api/v1/runner/cycle")
    assert cyc.status_code == 200 and "cycle" in cyc.json()
    mon = client.post("/api/v1/monitor")
    assert mon.status_code == 200 and "updated_or_closed" in mon.json()

    # Reset cleanly
    reset_dashboard_state()


@pytest.mark.asyncio
async def test_execution_respects_persisted_kill_switch_and_runner_prevents_duplicate_setup_type(tmp_path):
    settings = _make_settings(
        require_human_approval=False,
        max_simultaneous_positions=4,
        max_positions_per_symbol=3,
        data_dir=tmp_path / "ks-dup-runner-data",
    )
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "ks_dup.db")
    broker = MockBroker(base_price=2650.0, spread_price=0.15, initial_balance=10000.0)
    broker.inject_candles("M5", _make_trend_candles(120, "up", 5, hour_utc=13))
    broker.inject_candles("M15", _make_trend_candles(140, "up", 15, hour_utc=13))
    broker.inject_candles("H1", _make_trend_candles(100, "up", 60, hour_utc=13))
    broker.inject_candles("H4", _make_trend_candles(100, "up", 240, hour_utc=13))

    # 1. Runner executes at most 1 SCALP + 1 SETUP across 2 cycles (no duplicate stacking)
    runner = AutonomousTrader(broker=broker, journal=journal, mode="both", poll_seconds=0.5, auto_execute=True, settings=settings)
    await runner.run_forever(max_cycles=2)
    await broker.connect()
    open_pos = await broker.get_positions("XAUUSD")
    assert len(open_pos) <= 2
    assert runner.status.consecutive_errors == 0

    # 2. Persisted kill switch blocks both submit_for_approval and execute_proposal
    journal.set_state("emergency_shutdown", True)
    exec_engine = ExecutionEngine(broker=broker, journal=journal, settings=settings)
    prop = _make_proposal(entry=2650.0, sl=2640.0, tp=2670.0, lots=0.05)
    exec_engine.submit_for_approval(prop)
    assert prop.status == TradeStatus.REJECTED_RISK

    approved_prop = _make_proposal(entry=2650.0, sl=2640.0, tp=2670.0, lots=0.05)
    approved_prop.status = TradeStatus.APPROVED
    rec = await exec_engine.execute_proposal(approved_prop)
    assert rec.status == TradeStatus.REJECTED_RISK
    assert "emergency shutdown" in (rec.rejection_reason or "").lower()


@pytest.mark.asyncio
async def test_mt5_demo_execution_rejects_unsafe_settings_even_when_called_directly(tmp_path):
    settings=_make_settings(
        broker_type="mt5_demo",
        allow_live_trading=True,
        require_human_approval=False,
        mt5_server="Exness-MT5DemoX",
    )
    journal=TradeJournal(backend="sqlite",sqlite_path=tmp_path/"unsafe_execution.db")
    broker=MockBroker()
    proposal=_make_proposal()
    proposal.status=TradeStatus.APPROVED
    proposal.approved_by="human"
    engine=ExecutionEngine(broker=broker,journal=journal,settings=settings)

    record=await engine.execute_proposal(proposal)

    assert record.status == TradeStatus.REJECTED_RISK
    assert "ALLOW_LIVE_TRADING" in (record.rejection_reason or "")
    assert await broker.is_connected() is False


def test_mt5_demo_runner_cannot_enable_autonomous_execution(monkeypatch):
    monkeypatch.setenv("BULLIONYX_ENABLE_AUTONOMOUS_DEMO", "false")
    settings=_make_settings(broker_type="mt5_demo",mt5_server="Demo-Server")
    with pytest.raises(BrokerError,match="Autonomous execution is disabled"):
        AutonomousTrader(
            broker=MockBroker(),
            journal=TradeJournal(backend="sqlite"),
            auto_execute=True,
            settings=settings,
        )


def test_mt5_demo_runner_requires_explicit_autonomy_opt_in(monkeypatch, tmp_path):
    monkeypatch.setenv("BULLIONYX_ENABLE_AUTONOMOUS_DEMO", "true")
    settings=_make_settings(
        broker_type="mt5_demo",
        mt5_server="Demo-Server",
        require_human_approval=False,
    )
    runner = AutonomousTrader(
        broker=MockBroker(),
        journal=TradeJournal(backend="sqlite",sqlite_path=tmp_path/"autonomy.db"),
        auto_execute=True,
        settings=settings,
    )
    assert runner.auto_execute is True
    assert runner.status.auto_execute is True

 

@pytest.mark.asyncio
async def test_dashboard_runner_stop_leaves_open_positions_at_broker(tmp_path):
    broker = MockBroker(base_price=2650.0, spread_price=0.20, initial_balance=10000.0)
    await broker.connect()
    order = await broker.place_order(
        "XAUUSD",
        TradeDirection.BUY,
        0.01,
        stop_loss=2640.0,
        take_profit=2670.0,
    )
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "persistent-runner-stop.db",
    )
    now = datetime.now(timezone.utc)
    record = TradeRecord(
        trade_id="tr-persistent-stop",
        symbol="XAUUSD",
        direction=TradeDirection.BUY,
        entry_price=order.price_open,
        stop_loss=order.sl,
        take_profit=order.tp,
        position_size_lots=0.01,
        risk_amount_usd=10.0,
        status=TradeStatus.OPEN,
        broker_position_ticket=str(order.ticket),
        created_at=now,
        filled_at=now,
        metadata={"setup_type": "setup", "initial_risk_distance": 10.0, "atr": 1.0, "point": 0.01},
    )
    await journal.write(record)
    journal.set_state("ai_session_trade_ids", [record.trade_id])

    settings = _make_settings(
        ai_trader_enabled=False,
        broker_type="mock",
        journal_backend="sqlite",
        journal_sqlite_path=tmp_path / "persistent-runner-stop.db",
        data_dir=tmp_path / "runner-data",
    )
    runner = AutonomousTrader(
        broker=broker,
        journal=journal,
        auto_execute=True,
        settings=settings,
    )
    cycle_ran = asyncio.Event()

    async def idle_cycle():
        cycle_ran.set()
        return {"status": "ok"}

    runner.run_cycle = idle_cycle
    task = asyncio.create_task(runner.run_forever())
    await asyncio.wait_for(cycle_ran.wait(), timeout=5)
    runner.stop()
    await asyncio.wait_for(task, timeout=5)

    session = journal.get_state("ai_session_status", {})
    assert session["active"] is False
    assert session["last_runner_status"]["running"] is False
    assert session["last_runner_status"]["broker_connected"] is False

    await broker.connect()
    remaining = await broker.get_positions("XAUUSD")
    assert len(remaining) == 1
    assert remaining[0].ticket == order.ticket
    assert remaining[0].sl == pytest.approx(2640.0)
    assert remaining[0].tp == pytest.approx(2670.0)
    assert journal.get_state("ai_session_trade_ids") == [record.trade_id]
    await broker.disconnect()




@pytest.mark.asyncio
async def test_repeated_runner_errors_retry_without_persistent_entry_pause(tmp_path):
    broker = MockBroker(base_price=2650.0)
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "runner-self-heal.db",
    )
    # Simulate the stale flags written by the previous eight-error circuit breaker.
    journal.set_state("ai_runner_error_pause", True)
    journal.set_state("ai_pause_entries", True)
    settings = _make_settings(
        data_dir=tmp_path / "runner-self-heal-data",
        autonomous_strategy_radar_execution=True,
    )
    runner = AutonomousTrader(
        broker=broker,
        journal=journal,
        auto_execute=False,
        poll_seconds=0.1,
        settings=settings,
    )

    async def fail_cycle():
        raise RuntimeError("temporary MT5 cycle fault")

    runner.run_cycle = fail_cycle
    results = await runner.run_forever(max_cycles=8)

    assert len(results) == 8
    assert all(item["status"] == "error" for item in results)
    assert runner.status.consecutive_errors == 8
    assert journal.get_state("ai_runner_error_pause", False) is False
    assert journal.get_state("ai_owner_pause_entries", None) is False
    assert journal.get_state("ai_pause_entries", True) is False
    assert journal.get_state("ai_pause_entries_recovered_at")


@pytest.mark.asyncio
async def test_account_risk_block_rechecks_each_cycle_without_latching_owner_pause(tmp_path):
    broker = MockBroker(base_price=2650.0)
    await broker.connect()
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "runner-risk-recovery.db",
    )
    settings = _make_settings(
        data_dir=tmp_path / "runner-risk-recovery-data",
        autonomous_strategy_radar_execution=True,
    )
    runner = AutonomousTrader(
        broker=broker,
        journal=journal,
        auto_execute=True,
        settings=settings,
    )

    async def no_scan():
        return None

    async def no_radar_execution(**kwargs):
        return {"status": "no_fresh_unattempted_trigger", "orders_submitted": False}

    runner._scan_strategy_brain = no_scan
    runner._execute_strategy_radar_candidates = no_radar_execution
    risk_results = iter([
        (False, "temporary account risk test block"),
        (True, None),
    ])
    runner.execution.risk.can_trade_today = lambda **kwargs: next(risk_results)

    first = await runner.run_cycle()
    assert first["entry_scanning"] == "paused_by_risk_limit"
    assert journal.get_state("ai_risk_pause_reason") == "temporary account risk test block"
    assert journal.get_state("ai_owner_pause_entries", False) is False
    assert journal.get_state("ai_pause_entries", False) is False

    second = await runner.run_cycle()
    assert second["strategy_radar_execution"]["status"] == "no_fresh_unattempted_trigger"
    assert journal.get_state("ai_risk_pause_reason") is None
    assert journal.get_state("ai_owner_pause_entries", False) is False
    await broker.disconnect()


def test_risk_and_execution_boundaries_reject_non_xauusd_proposals(tmp_path):
    settings = _make_settings()
    proposal = _make_proposal()
    proposal.symbol = "EURUSD"
    account = _make_account()

    risk_result = RiskEngine(settings).check_proposal(proposal, account)
    assert not risk_result.passed
    assert any("XAUUSD-only" in item for item in risk_result.violations)


@pytest.mark.asyncio
async def test_execution_rejects_non_xauusd_before_connecting_or_requesting_spec(tmp_path):
    settings = _make_settings()
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "non-gold.db")
    broker = MockBroker()
    proposal = _make_proposal()
    proposal.symbol = "EURUSD"
    proposal.status = TradeStatus.APPROVED
    proposal.approved_by = "tester"

    record = await ExecutionEngine(
        broker=broker, journal=journal, settings=settings
    ).execute_proposal(proposal)

    assert record.status == TradeStatus.REJECTED_RISK
    assert "XAUUSD-only" in (record.rejection_reason or "")
    assert await broker.is_connected() is False


def test_local_performance_metrics_count_only_closed_trades_by_close_time():
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    closed_inside = TradeRecord(
        trade_id="closed-inside-period",
        symbol="XAUUSD",
        direction=TradeDirection.BUY,
        position_size_lots=0.01,
        pnl_usd=12.0,
        status=TradeStatus.CLOSED,
        created_at=now - timedelta(days=2),
        closed_at=now - timedelta(minutes=10),
    )
    closed_outside = TradeRecord(
        trade_id="closed-outside-period",
        symbol="XAUUSD",
        direction=TradeDirection.SELL,
        position_size_lots=0.01,
        pnl_usd=-5.0,
        status=TradeStatus.CLOSED,
        created_at=now - timedelta(minutes=10),
        closed_at=now - timedelta(hours=2),
    )
    pending = TradeRecord(
        trade_id="pending-proposal",
        symbol="XAUUSD",
        direction=TradeDirection.BUY,
        position_size_lots=0.01,
        pnl_usd=None,
        status=TradeStatus.PENDING_APPROVAL,
        created_at=now - timedelta(minutes=5),
    )

    metrics = compute_metrics_from_records(
        [closed_inside, closed_outside, pending],
        period_start=now - timedelta(hours=1),
        period_end=now,
        initial_equity=1000.0,
    )

    assert metrics.total_trades == 1
    assert metrics.winning_trades == 1
    assert metrics.losing_trades == 0
    assert metrics.total_pnl_usd == 12.0
    assert metrics.sharpe_ratio is None



def test_final_risk_and_execution_gates_reject_xauusd_lookalikes(tmp_path):
    settings = _make_settings()
    proposal = _make_proposal()
    proposal.symbol = "XAUUSDFAKE"
    account = _make_account()

    risk_result = RiskEngine(settings).check_proposal(proposal, account)
    assert not risk_result.passed
    assert any("XAUUSD-only" in item for item in risk_result.violations)


@pytest.mark.asyncio
async def test_execution_rejects_xauusd_lookalike_before_broker_connect(tmp_path):
    settings = _make_settings()
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "fake-gold.db")
    broker = MockBroker()
    proposal = _make_proposal()
    proposal.symbol = "XAUUSDFAKE"
    proposal.status = TradeStatus.APPROVED
    proposal.approved_by = "tester"

    record = await ExecutionEngine(
        broker=broker, journal=journal, settings=settings
    ).execute_proposal(proposal)

    assert record.status == TradeStatus.REJECTED_RISK
    assert "XAUUSD-only" in (record.rejection_reason or "")
    assert await broker.is_connected() is False



def test_deterministic_autonomous_demo_profile_enables_radar_execution_and_3r():
    demo = _make_settings(
        broker_type="mt5_demo",
        max_risk_per_trade_pct=0.25,
        max_daily_loss_pct=1.0,
        max_drawdown_pct=2.0,
        max_total_exposure_pct=20.0,
        ai_min_confidence=0.62,
    )
    apply_autonomous_demo_profile(demo)
    assert demo.autonomous_demo_risk_profile == "deterministic_strategy_radar_1_to_3_multi"
    assert demo.autonomous_strategy_radar_execution is True
    assert demo.max_risk_per_trade_pct == 3.0
    assert demo.max_daily_loss_pct == 0.0
    assert demo.max_drawdown_pct == 0.0
    assert demo.max_simultaneous_positions == 0
    assert demo.max_positions_per_symbol == 0
    assert demo.max_total_exposure_pct == 10.0
    assert "autonomous_demo_max_lot_per_trade" not in demo.model_fields
    assert demo.autonomous_demo_max_free_margin_utilization_pct == 80.0
    assert demo.autonomous_demo_preferred_min_lot == 0.10
    assert demo.autonomous_demo_target_rr_m5 == 1.5
    assert demo.autonomous_demo_target_rr_m15 == 1.75
    assert demo.autonomous_demo_target_rr_h1 == 2.0
    assert demo.autonomous_demo_target_rr_h4 == 2.5
    assert demo.autonomous_demo_take_profit_capture_enabled is True
    assert demo.autonomous_demo_tp_near_target_r == 0.10
    assert demo.autonomous_demo_tp_reversal_r == 0.15
    assert demo.min_risk_reward_ratio == 1.5
    assert demo.daily_profit_target_pct == 0.0
    assert demo.require_strategy_confirmation is True

    mock = _make_settings(broker_type="mock", max_risk_per_trade_pct=1.0)
    apply_autonomous_demo_profile(mock)
    assert mock.max_risk_per_trade_pct == 1.0
    assert mock.autonomous_strategy_radar_execution is False
    assert mock.autonomous_demo_risk_profile == "standard"


def test_strategy_confirmation_requires_fresh_trigger_in_same_direction():
    trigger = {
        "strategy_id": "S01",
        "strategy": "Trend pullback",
        "state": "TRIGGERED",
        "direction": "buy",
        "timeframe": "M15",
    }
    assert DecisionEngine._matching_strategy_trigger([trigger], "buy") == trigger
    assert DecisionEngine._matching_strategy_trigger([trigger], "sell") is None

    armed = {**trigger, "state": "ARMED"}
    assert DecisionEngine._matching_strategy_trigger([armed], "buy") is None





def test_autonomous_demo_uses_live_balance_and_ignores_historical_peak():
    demo = _make_settings(
        broker_type="mt5_demo",
        max_risk_per_trade_pct=0.25,
        max_daily_loss_pct=2.0,
        max_drawdown_pct=10.0,
        max_total_exposure_pct=20.0,
    )
    apply_autonomous_demo_profile(demo)
    risk = RiskEngine(demo)

    account = _make_account(equity=8900.0)
    account.balance = 10000.0
    proposal = _make_proposal(
        entry=2650.0,
        sl=2640.0,
        tp=2680.0,
        lots=0.10,
        risk_usd=100.0,
        rr=3.0,
    )

    # An 11% current floating loss is measured against the live balance, but
    # this autonomous profile has no historical peak-to-trough order blocker.
    result = risk.check_proposal(proposal, account, peak_equity=30000.0)
    assert result.passed, result.violations
    assert result.current_drawdown_pct == pytest.approx(11.0)
    assert result.max_drawdown_pct == 0.0

    # The 3% sizing ceiling and exposure allowance use the current $10,000
    # balance, not the $8,900 equity or the stale $30,000 peak.
    assert result.max_position_size_lots == pytest.approx(0.30)
    assert result.exposure_limit_usd == pytest.approx(account.free_margin * 0.80)

    allowed, reason = risk.can_trade_today(account, peak_equity=30000.0)
    assert allowed is True
    assert reason is None




def test_autonomous_demo_uses_live_free_margin_with_twenty_percent_reserve():
    demo = _make_settings(
        broker_type="mt5_demo",
        max_risk_per_trade_pct=0.25,
        max_total_exposure_pct=20.0,
    )
    apply_autonomous_demo_profile(demo)
    account = _make_account(equity=10000.0)
    account.balance = 10000.0
    account.margin = 9000.0
    account.free_margin = 1000.0
    proposal = _make_proposal(
        entry=2650.0,
        sl=2640.0,
        tp=2680.0,
        lots=0.30,
        risk_usd=300.0,
        rr=3.0,
    )

    result = RiskEngine(demo).check_proposal(proposal, account)
    assert result.passed, result.violations
    assert result.exposure_limit_usd == pytest.approx(9800.0)
    assert result.exposure_used_usd == pytest.approx(9795.0)

    oversized = _make_proposal(
        entry=2650.0,
        sl=2640.0,
        tp=2680.0,
        lots=0.32,
        risk_usd=320.0,
        rr=3.0,
    )
    rejected = RiskEngine(demo).check_proposal(oversized, account)
    assert not rejected.passed
    assert any("free margin" in item.lower() for item in rejected.violations)
    assert any("Risk per trade" in item for item in rejected.violations)


def test_autonomous_demo_sizes_position_from_live_balance_risk_and_margin():
    demo = _make_settings(
        broker_type="mt5_demo",
        max_risk_per_trade_pct=0.25,
        max_total_exposure_pct=20.0,
    )
    apply_autonomous_demo_profile(demo)
    account = _make_account(equity=100000.0)

    entry = 2650.0
    stop_loss = 2649.74
    take_profit = 2650.78
    contract_size = 100.0
    lot_step = 0.01
    stop_distance = abs(entry - stop_loss)

    risk_budget = account.balance * demo.max_risk_per_trade_pct / 100.0
    risk_lot_ceiling = risk_budget / (stop_distance * contract_size)
    margin_budget = (
        account.free_margin
        * demo.autonomous_demo_max_free_margin_utilization_pct
        / 100.0
    )
    margin_per_lot = entry * contract_size / account.leverage
    margin_lot_ceiling = margin_budget / margin_per_lot
    calculated_lots = (
        math.floor(min(risk_lot_ceiling, margin_lot_ceiling) / lot_step + 1e-12)
        * lot_step
    )

    proposal = _make_proposal(
        entry=entry,
        sl=stop_loss,
        tp=take_profit,
        lots=calculated_lots,
        risk_usd=calculated_lots * stop_distance * contract_size,
        rr=3.0,
    )

    result = RiskEngine(demo).check_proposal(proposal, account)
    assert result.passed, result.violations
    expected_risk_ceiling = math.floor(risk_lot_ceiling / lot_step + 1e-12) * lot_step
    assert result.max_position_size_lots == pytest.approx(expected_risk_ceiling)
    assert result.adjusted_position_size_lots == pytest.approx(calculated_lots)
    assert calculated_lots > 1.0


def test_daily_loss_cap_uses_persisted_day_start_equity():
    settings = _make_settings(
        max_risk_per_trade_pct=15.0,
        max_daily_loss_pct=27.75,
    )
    risk = RiskEngine(settings)
    account = _make_account(equity=300.0)
    proposal = _make_proposal(
        entry=2650.0, sl=2640.0, tp=2675.0,
        lots=0.01, risk_usd=10.0, rr=2.5,
    )

    result = risk.check_proposal(
        proposal,
        account,
        daily_loss_usd=267.5,
        daily_loss_reference_equity=1000.0,
    )
    assert result.daily_loss_limit_usd == pytest.approx(277.5)
    assert result.passed is True

    allowed, reason = risk.can_trade_today(
        account,
        daily_loss_usd=267.5,
        daily_loss_reference_equity=1000.0,
    )
    assert allowed is True
    assert reason is None

    blocked, blocked_reason = risk.can_trade_today(
        account,
        daily_loss_usd=277.5,
        daily_loss_reference_equity=1000.0,
    )
    assert blocked is False
    assert "Daily loss limit reached" in (blocked_reason or "")



def test_journal_execution_claim_is_single_use_across_instances(tmp_path):
    path = tmp_path / "shared.db"
    first = TradeJournal(backend="sqlite", sqlite_path=path)
    second = TradeJournal(backend="sqlite", sqlite_path=path)
    assert first.claim_execution("proposal-once") is True
    assert second.claim_execution("proposal-once") is False
    first.finish_execution_claim("proposal-once", "filled", {"ticket": 123})
    assert second.claim_execution("proposal-once") is False


def test_auto_journal_backend_is_pinned_across_process_restarts(monkeypatch, tmp_path):
    path = tmp_path / "journal.db"
    monkeypatch.setattr(TradeJournal, "_probe_auto_backend", lambda self: "sqlite")
    first = TradeJournal(backend="auto", sqlite_path=path)
    assert first.backend == "sqlite"
    monkeypatch.setattr(TradeJournal, "_probe_auto_backend", lambda self: "postgres")
    second = TradeJournal(backend="auto", sqlite_path=path)
    assert second.backend == "sqlite"
    assert path.with_name(path.name + ".backend").read_text().strip() == "sqlite"



def test_news_guard_blocks_high_risk_and_official_calendar_window(tmp_path):
    from gie.trading.news_guard import news_blackout_reason

    settings = _make_settings(
        broker_type="mt5_demo",
        news_blackout_minutes_before=30,
        news_blackout_minutes_after=30,
        ai_news_refresh_seconds=1800,
    )
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "news.db")
    proposal = _make_proposal()
    proposal.fundamental_assessment = SimpleNamespace(
        news_risk="medium",
        timestamp=datetime.now(timezone.utc),
    )
    journal.set_state("xau_news_calendar_status", {
        "status": "ok",
        "last_success_at": datetime.now(timezone.utc).isoformat(),
        "event_count": 1,
    })
    journal.set_state("xau_news_blackout_events", [{
        "event_at": (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(),
        "impact": "high", "currency": "USD", "title": "Future CPI release",
        "source_url": "https://www.bls.gov/schedule/news_release/bls.ics",
    }])
    assert news_blackout_reason(proposal=proposal, journal=journal, settings=settings) is None

    proposal.fundamental_assessment.news_risk = "high"
    assert "High news risk" in news_blackout_reason(
        proposal=proposal, journal=journal, settings=settings
    )

    proposal.fundamental_assessment.news_risk = "medium"
    journal.set_state("xau_news_blackout_events", [{
        "event_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        "impact": "high", "currency": "USD", "title": "CPI release",
        "source_url": "https://www.bls.gov/schedule/news_release/cpi.htm",
    }])
    assert "CPI release" in news_blackout_reason(
        proposal=proposal, journal=journal, settings=settings
    )


def test_news_guard_fails_closed_when_demo_assessment_missing(tmp_path):
    from gie.trading.news_guard import news_blackout_reason

    settings = _make_settings(broker_type="mt5_demo")
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "no-news.db")
    proposal = _make_proposal()
    proposal.fundamental_assessment = None
    journal.set_state("xau_news_calendar_status", {
        "status": "ok",
        "last_success_at": datetime.now(timezone.utc).isoformat(),
        "event_count": 1,
    })
    journal.set_state("xau_news_blackout_events", [{
        "event_at": (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(),
        "impact": "high", "currency": "USD", "title": "Future CPI release",
        "source_url": "https://www.bls.gov/schedule/news_release/bls.ics",
    }])
    assert "missing" in news_blackout_reason(
        proposal=proposal, journal=journal, settings=settings
    ).lower()



def test_symbol_execution_claim_allows_two_xauusd_positions_but_enforces_capacity(tmp_path):
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "symbol-slots.db")
    assert journal.claim_execution(
        "proposal-one", "XAUUSD",
        max_simultaneous_positions=2, max_positions_per_symbol=2,
    ) is True
    assert journal.claim_execution(
        "proposal-two", "XAUUSD",
        max_simultaneous_positions=2, max_positions_per_symbol=2,
    ) is True
    assert journal.claim_execution(
        "proposal-three", "XAUUSD",
        max_simultaneous_positions=2, max_positions_per_symbol=2,
    ) is False

    # A proposal remains single-use even when a second slot becomes available.
    journal.release_execution_symbol("proposal-one")
    assert journal.claim_execution(
        "proposal-one", "XAUUSD",
        max_simultaneous_positions=2, max_positions_per_symbol=2,
    ) is False
    assert journal.claim_execution(
        "proposal-three", "XAUUSD",
        max_simultaneous_positions=2, max_positions_per_symbol=2,
    ) is True


def test_legacy_sqlite_symbol_claim_table_migrates_to_multi_position_schema(tmp_path):
    import sqlite3

    path = tmp_path / "legacy-symbol-claims.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            """CREATE TABLE trade_active_symbol_claims (
                symbol TEXT PRIMARY KEY,
                proposal_id TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            """INSERT INTO trade_active_symbol_claims(symbol,proposal_id,created_at)
               VALUES ('XAUUSD','legacy-open-proposal','2026-12-28T10:00:00+00:00')"""
        )

    journal = TradeJournal(backend="sqlite", sqlite_path=path)
    claims = journal.list_active_symbol_claims()
    assert [row["proposal_id"] for row in claims] == ["legacy-open-proposal"]

    with sqlite3.connect(path) as conn:
        columns = conn.execute("PRAGMA table_info(trade_active_symbol_claims)").fetchall()
    primary_key_columns = [
        row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5] > 0
    ]
    assert primary_key_columns == ["symbol", "proposal_id"]

    assert journal.claim_execution(
        "new-concurrent-proposal", "XAUUSD",
        max_simultaneous_positions=2, max_positions_per_symbol=2,
    ) is True


def test_mt5_sync_releases_aged_symbol_lock_when_broker_is_flat(tmp_path):
    from gie.trading.mt5_sync import MT5TradeSynchronizer

    now = datetime.now(timezone.utc)

    class MemoryJournal:
        def __init__(self):
            self.released = []
            self.finished = []

        def list_active_symbol_claims(self):
            return [{
                "proposal_id": "old-gold-proposal",
                "symbol": "XAUUSD",
                "created_at": now - timedelta(minutes=3),
            }]

        def release_execution_symbol(self, proposal_id):
            self.released.append(proposal_id)

        def finish_execution_claim(self, proposal_id, status, detail):
            self.finished.append((proposal_id, status, detail))

    journal = MemoryJournal()
    synchronizer = object.__new__(MT5TradeSynchronizer)
    synchronizer.journal = journal

    # Even when the history result contains an old entry, a fresh flat
    # positions/orders snapshot means the symbol-wide live-exposure lock
    # must not remain stuck.
    old_entry = SimpleNamespace(
        symbol="XAUUSD",
        entry="in",
        magic=202601,
        time=now - timedelta(days=3),
        comment="BYX-ST-old",
    )
    synchronizer._reconcile_unfilled_symbol_reservations([], [], [old_entry], now)

    assert journal.released == ["old-gold-proposal"]
    assert journal.finished[0][0:2] == (
        "old-gold-proposal",
        "reconciled_no_broker_exposure",
    )


def test_mt5_sync_keeps_symbol_lock_while_broker_reports_live_gold_exposure(tmp_path):
    from gie.trading.mt5_sync import MT5TradeSynchronizer

    now = datetime.now(timezone.utc)

    class MemoryJournal:
        def __init__(self):
            self.released = []

        def list_active_symbol_claims(self):
            return [{
                "proposal_id": "old-gold-proposal",
                "symbol": "XAUUSD",
                "created_at": now - timedelta(minutes=3),
            }]

        def release_execution_symbol(self, proposal_id):
            self.released.append(proposal_id)

        def finish_execution_claim(self, *args, **kwargs):
            raise AssertionError("A live broker exposure must retain the symbol lock.")

    journal = MemoryJournal()
    synchronizer = object.__new__(MT5TradeSynchronizer)
    synchronizer.journal = journal

    synchronizer._reconcile_unfilled_symbol_reservations(
        [SimpleNamespace(symbol="XAUUSD")],
        [],
        [],
        now,
    )
    assert journal.released == []


def test_mt5_sync_releases_closed_trade_slot_while_another_gold_position_remains(tmp_path):
    from gie.trading.mt5_sync import MT5TradeSynchronizer

    now = datetime.now(timezone.utc)

    class MemoryJournal:
        def __init__(self):
            self.released = []
            self.finished = []

        def list_active_symbol_claims(self):
            return [
                {
                    "proposal_id": "closed-proposal",
                    "symbol": "XAUUSD",
                    "created_at": now - timedelta(minutes=10),
                },
                {
                    "proposal_id": "still-open-proposal",
                    "symbol": "XAUUSD",
                    "created_at": now - timedelta(minutes=5),
                },
            ]

        def release_execution_symbol(self, proposal_id):
            self.released.append(proposal_id)

        def finish_execution_claim(self, proposal_id, status, detail):
            self.finished.append((proposal_id, status, detail))

    journal = MemoryJournal()
    synchronizer = object.__new__(MT5TradeSynchronizer)
    synchronizer.journal = journal

    records = [
        SimpleNamespace(
            proposal_id="closed-proposal",
            trade_id="closed-trade",
            status=TradeStatus.CLOSED,
        ),
        SimpleNamespace(
            proposal_id="still-open-proposal",
            trade_id="open-trade",
            status=TradeStatus.OPEN,
        ),
    ]
    synchronizer._reconcile_unfilled_symbol_reservations(
        [SimpleNamespace(symbol="XAUUSD")],
        [],
        [],
        now,
        records=records,
    )

    assert journal.released == ["closed-proposal"]
    assert journal.finished[0][0:2] == (
        "closed-proposal",
        "reconciled_position_closed",
    )


def test_official_calendar_parsers_handle_bls_bea_and_fomc():
    from gie.trading.news_guard import (
        _high_impact_bls_events,
        _parse_bea_schedule,
        _parse_fomc_calendar,
    )

    ics = """BEGIN:VCALENDAR
BEGIN:VEVENT
DTSTART;TZID=America/New_York:20270108T083000
SUMMARY:Employment Situation
END:VEVENT
END:VCALENDAR
"""
    bls = _high_impact_bls_events(ics)
    assert len(bls) == 1
    assert bls[0]["provider"] == "BLS"

    bea_html = (
        "<div>Year 2027</div><table><tr><td>January 28</td><td>8:30 AM</td>"
        "<td>News</td><td>GDP (Advance Estimate), 4th Quarter 2026</td></tr></table>"
    )
    bea = _parse_bea_schedule(bea_html, "https://www.bea.gov/news/schedule/next-year")
    assert len(bea) == 1
    assert bea[0]["provider"] == "BEA"

    fed_html = (
        "<h2>2027 FOMC Meetings</h2><p>January 26-27 March 16-17* "
        "October 26-27 Monetary Policy Strategy Meeting</p>"
    )
    fomc = _parse_fomc_calendar(fed_html, datetime(2026, 12, 28, tzinfo=timezone.utc))
    assert len(fomc) == 2
    assert all(item["provider"] == "Federal Reserve" for item in fomc)



def test_fomc_parser_does_not_skip_ordinary_meetings_before_strategy_meeting():
    from gie.trading.news_guard import _parse_fomc_calendar

    html = (
        "<h2>2027 FOMC Meetings</h2><p>January 26-27 March 16-17* "
        "October 26-27 Monetary Policy Strategy Meeting</p>"
    )
    events = _parse_fomc_calendar(
        html, datetime(2026, 12, 28, tzinfo=timezone.utc)
    )
    assert [event["title"].split("—")[0].strip() for event in events] == [
        "FOMC policy decision", "FOMC policy decision"
    ]

def test_symbol_execution_claims_allow_unlimited_concurrent_xauusd_reservations(tmp_path):
    journal = TradeJournal(backend="sqlite", sqlite_path=tmp_path / "unlimited-symbol-slots.db")
    for index in range(12):
        assert journal.claim_execution(
            f"unlimited-proposal-{index}",
            "XAUUSD",
            max_simultaneous_positions=0,
            max_positions_per_symbol=0,
        ) is True

    assert len(journal.list_active_symbol_claims()) == 12
    # Unlimited capacity does not disable proposal-level idempotency.
    assert journal.claim_execution(
        "unlimited-proposal-0",
        "XAUUSD",
        max_simultaneous_positions=0,
        max_positions_per_symbol=0,
    ) is False
