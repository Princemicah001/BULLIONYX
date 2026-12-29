from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from gie.config import Settings, apply_autonomous_demo_profile
from gie.trading.execution import ExecutionEngine
from gie.trading.news_guard import news_blackout_reason
from gie.trading.radar_execution import build_strategy_radar_proposal
from gie.trading.risk import RiskEngine
from gie.trading.runner import AutonomousTrader, RunnerStatus
from gie.trading.types import (
    BrokerAccount,
    BrokerPrice,
    InstrumentSpec,
    TradeDirection,
    TradeStatus,
)


def _demo_account() -> BrokerAccount:
    return BrokerAccount(
        login="8139",
        balance=1008.86,
        equity=1008.86,
        margin=0.0,
        free_margin=1008.86,
        currency="USD",
        leverage=100,
        server="MetaQuotes-Demo",
        trade_allowed=True,
    )


def _candidate(state: str = "TRIGGERED", direction: str = "sell") -> dict:
    return {
        "strategy_id": "S04",
        "strategy": "20/50/190 EMA alignment",
        "state": state,
        "direction": direction,
        "timeframe": "H1",
        "source_bar_at": datetime.now(timezone.utc).isoformat(),
        "reference_entry": 3601.08,
        "reference_stop": 3626.16 if direction == "sell" else 3576.0,
        "reference_target": 3525.84 if direction == "sell" else 3676.32,
        "reference_risk_reward": 3.0,
        "event_key": "S04|sell|H1|test|TRIGGERED",
        "rationale": "H1 price and EMAs aligned.",
        "invalidation": "Close beyond structural stop.",
        "data_source": "MT5 broker XAUUSD completed OHLC",
    }


def _settings(**overrides) -> Settings:
    values = {
        "_env_file": None,
        "broker_type": "mt5_demo",
        "max_risk_per_trade_pct": 3.0,
        "max_daily_loss_pct": 0.0,
        "max_drawdown_pct": 10.0,
        "min_risk_reward_ratio": 3.0,
        "max_tick_age_seconds": 30.0,
        "max_simultaneous_positions": 1,
        "max_positions_per_symbol": 1,
        "max_total_exposure_pct": 10.0,
        "mandatory_stop_loss": True,
        "allow_live_trading": False,
    }
    values.update(overrides)
    settings = Settings(**values)
    apply_autonomous_demo_profile(settings)
    return settings


def _spec() -> InstrumentSpec:
    return InstrumentSpec(
        symbol="XAUUSD",
        digits=2,
        point=0.01,
        tick_size=0.01,
        tick_value=1.0,
        contract_size=100.0,
        min_lot=0.01,
        max_lot=100.0,
        lot_step=0.01,
        trade_allowed=True,
    )


def test_strategy_radar_uses_timeframe_capped_sell_target_without_ai():
    now = datetime.now(timezone.utc)
    price = BrokerPrice(
        symbol="XAUUSD",
        bid=3601.00,
        ask=3601.15,
        spread=0.15,
        timestamp=now,
        point=0.01,
    )
    proposal, reason = build_strategy_radar_proposal(
        candidate=_candidate(),
        account=_demo_account(),
        spec=_spec(),
        price=price,
        settings=_settings(),
        now=now,
    )

    assert reason is None
    assert proposal is not None
    assert proposal.direction == TradeDirection.SELL
    assert proposal.technical_signal is not None
    assert proposal.technical_signal.source == "strategy_brain"
    assert proposal.fundamental_assessment is None
    assert proposal.position_size_lots == 0.01
    assert "preferred_min_volume_met=False" in proposal.evidence
    assert "preferred_min_volume_limiter=per_trade_risk_budget" in proposal.evidence
    assert abs(proposal.risk_reward_ratio - 2.0) <= 1e-9
    assert "radar_reference_reward_risk=3.0000R" in proposal.evidence
    assert "timeframe_target_cap=2.0000R" in proposal.evidence
    assert "selected_target_reward_risk=2.0000R" in proposal.evidence
    assert abs(proposal.entry_price - proposal.stop_loss) > 0
    assert abs(
        abs(proposal.entry_price - proposal.take_profit)
        - 2.0 * abs(proposal.entry_price - proposal.stop_loss)
    ) <= 1e-9
    assert proposal.risk_amount_usd <= _demo_account().balance * 0.03




def test_strategy_radar_position_budget_uses_balance_not_higher_equity():
    now = datetime.now(timezone.utc)
    account = _demo_account()
    account.balance = 1000.0
    account.equity = 4000.0
    price = BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now)

    proposal, reason = build_strategy_radar_proposal(
        candidate=_candidate(),
        account=account,
        spec=_spec(),
        price=price,
        settings=_settings(),
        now=now,
    )

    assert reason is None
    assert proposal is not None
    assert proposal.position_size_lots == 0.01
    assert proposal.risk_amount_usd <= account.balance * 0.03


def test_strategy_radar_selects_maximum_volume_within_live_free_margin():
    now = datetime.now(timezone.utc)
    account = _demo_account()
    account.balance = 10000.0
    account.equity = 10000.0
    account.margin = 9000.0
    account.free_margin = 1000.0
    candidate = _candidate()
    candidate["reference_stop"] = 3601.26
    price = BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now)

    proposal, reason = build_strategy_radar_proposal(
        candidate=candidate,
        account=account,
        spec=_spec(),
        price=price,
        settings=_settings(),
        now=now,
    )

    assert reason is None
    assert proposal is not None
    # 80% of $1,000 free margin permits $800 margin. At this XAUUSD price
    # and 1:100 leverage, 0.22 lots is the largest valid 0.01-step volume.
    assert proposal.position_size_lots == 0.22
    assert proposal.risk_amount_usd <= account.balance * 0.03
    assert proposal.position_size_lots * proposal.entry_price * 100.0 / account.leverage <= 800.0


def test_strategy_radar_scales_volume_to_live_risk_and_margin_capacity():
    now = datetime.now(timezone.utc)
    account = _demo_account()
    account.balance = 10000.0
    account.equity = 10000.0
    account.margin = 0.0
    account.free_margin = 10000.0
    candidate = _candidate()
    candidate["reference_stop"] = 3601.26
    price = BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now)

    proposal, reason = build_strategy_radar_proposal(
        candidate=candidate,
        account=account,
        spec=_spec(),
        price=price,
        settings=_settings(),
        now=now,
    )

    assert reason is None
    assert proposal is not None
    assert proposal.position_size_lots > 1.0
    assert proposal.position_size_lots <= _spec().max_lot
    assert proposal.risk_amount_usd <= account.balance * 0.03
    assert proposal.position_size_lots * proposal.entry_price * 100.0 / account.leverage <= account.free_margin * 0.80
    risk_result = RiskEngine(_settings()).check_proposal(
        proposal, account, spec=_spec(), spread_points=15.0
    )
    assert risk_result.passed, risk_result.violations
    assert risk_result.adjusted_position_size_lots == proposal.position_size_lots


def test_strategy_radar_never_executes_armed_watch_candidate():
    now = datetime.now(timezone.utc)
    price = BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now)
    proposal, reason = build_strategy_radar_proposal(
        candidate=_candidate(state="ARMED"),
        account=_demo_account(),
        spec=_spec(),
        price=price,
        settings=_settings(),
        now=now,
    )
    assert proposal is None
    assert "TRIGGERED" in reason


def test_strategy_radar_rejects_minimum_lot_that_exceeds_per_trade_budget():
    now = datetime.now(timezone.utc)
    price = BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now)
    candidate = _candidate()
    candidate["reference_stop"] = 3641.00
    proposal, reason = build_strategy_radar_proposal(
        candidate=candidate,
        account=_demo_account(),
        spec=_spec(),
        price=price,
        settings=_settings(),
        now=now,
    )
    assert proposal is None
    assert "minimum volume" in reason


def test_strategy_radar_uses_shorter_m5_target_and_never_stretches_candidate_target():
    now = datetime.now(timezone.utc)
    candidate = _candidate()
    candidate["timeframe"] = "M5"
    price = BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now)

    proposal, reason = build_strategy_radar_proposal(
        candidate=candidate,
        account=_demo_account(),
        spec=_spec(),
        price=price,
        settings=_settings(),
        now=now,
    )

    assert reason is None
    assert proposal is not None
    assert proposal.risk_reward_ratio == 1.5
    assert "timeframe_target_cap=1.5000R" in proposal.evidence
    assert "selected_target_reward_risk=1.5000R" in proposal.evidence

    candidate["reference_target"] = (
        candidate["reference_entry"]
        - abs(candidate["reference_entry"] - candidate["reference_stop"]) * 1.4
    )
    proposal, reason = build_strategy_radar_proposal(
        candidate=candidate,
        account=_demo_account(),
        spec=_spec(),
        price=price,
        settings=_settings(),
        now=now,
    )
    assert proposal is None
    assert "target will not be stretched" in reason


def test_strategy_radar_m15_target_horizon_is_shorter_than_h1():
    now = datetime.now(timezone.utc)
    candidate = _candidate()
    candidate["timeframe"] = "M15"
    proposal, reason = build_strategy_radar_proposal(
        candidate=candidate,
        account=_demo_account(),
        spec=_spec(),
        price=BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now),
        settings=_settings(),
        now=now,
    )
    assert reason is None
    assert proposal is not None
    assert abs(proposal.risk_reward_ratio - 1.75) <= 1e-9


def test_target_approach_reversal_captures_near_tp_buy_profit():
    engine = object.__new__(ExecutionEngine)
    engine.settings = _settings(
        autonomous_demo_tp_near_target_r=0.10,
        autonomous_demo_tp_reversal_r=0.15,
    )
    record = SimpleNamespace(
        direction=TradeDirection.BUY,
        entry_price=3600.0,
        stop_loss=3595.0,
        take_profit=3610.0,
        metadata={
            "strategy_radar_managed": True,
            "initial_risk_distance": 5.0,
        },
    )
    position = SimpleNamespace(price_open=3600.0, sl=3595.0, tp=3610.0, type="buy")
    near_quote = BrokerPrice("XAUUSD", 3609.60, 3609.80, 0.20, datetime.now(timezone.utc))
    reversal_quote = BrokerPrice("XAUUSD", 3608.50, 3608.70, 0.20, datetime.now(timezone.utc))

    assert engine._target_approach_reversal_reason(position, record, near_quote) is None
    assert record.metadata["target_capture_near_seen"] is True
    assert record.metadata["target_capture_best_price"] == 3609.6
    assert engine._target_approach_reversal_reason(position, record, reversal_quote) == (
        "near_take_profit_reversal_profit_capture"
    )


def test_target_approach_reversal_captures_near_tp_sell_profit():
    engine = object.__new__(ExecutionEngine)
    engine.settings = _settings(
        autonomous_demo_tp_near_target_r=0.10,
        autonomous_demo_tp_reversal_r=0.15,
    )
    record = SimpleNamespace(
        direction=TradeDirection.SELL,
        entry_price=3600.0,
        stop_loss=3605.0,
        take_profit=3590.0,
        metadata={
            "strategy_radar_managed": True,
            "initial_risk_distance": 5.0,
        },
    )
    position = SimpleNamespace(price_open=3600.0, sl=3605.0, tp=3590.0, type="sell")
    near_quote = BrokerPrice("XAUUSD", 3590.20, 3590.40, 0.20, datetime.now(timezone.utc))
    reversal_quote = BrokerPrice("XAUUSD", 3591.30, 3591.50, 0.20, datetime.now(timezone.utc))

    assert engine._target_approach_reversal_reason(position, record, near_quote) is None
    assert record.metadata["target_capture_near_seen"] is True
    assert engine._target_approach_reversal_reason(position, record, reversal_quote) == (
        "near_take_profit_reversal_profit_capture"
    )


def test_legacy_radar_position_tp_is_tightened_to_timeframe_target_horizon():
    engine = object.__new__(ExecutionEngine)
    engine.settings = _settings()
    modifications = []
    updates = []

    class FakeBroker:
        async def modify_position(self, ticket, stop_loss=None, take_profit=None):
            modifications.append((ticket, stop_loss, take_profit))
            return SimpleNamespace(tp=take_profit)

    class FakeJournal:
        async def update(self, record):
            updates.append(record.trade_id)

    engine.broker = FakeBroker()
    engine.journal = FakeJournal()
    record = SimpleNamespace(
        trade_id="legacy-radar-trade",
        direction=TradeDirection.BUY,
        entry_price=3600.0,
        stop_loss=3595.0,
        take_profit=3615.0,
        status=TradeStatus.OPEN,
        metadata={
            "reasoning": "Deterministic Strategy Brain S04 SELL from a completed H1 XAUUSD bar",
            "timeframe": "M5",
            "initial_stop_loss": 3595.0,
            "initial_risk_distance": 5.0,
            "digits": 2,
        },
    )
    position = SimpleNamespace(ticket=771, type="buy", price_open=3600.0, sl=3595.0, tp=3615.0)
    quote = BrokerPrice("XAUUSD", 3605.0, 3605.2, 0.2, datetime.now(timezone.utc))

    updated = asyncio.run(engine._apply_strategy_target_horizon(position, record, quote))

    assert updated is record
    assert modifications == [(771, 3595.0, 3607.5)]
    assert record.take_profit == 3607.5
    assert position.tp == 3607.5
    assert record.metadata["previous_take_profit_before_horizon_cap"] == 3615.0
    assert record.metadata["target_horizon_cap_r"] == 1.5
    assert updates == ["legacy-radar-trade"]


def test_legacy_target_recalibration_never_widens_live_broker_tp():
    engine = object.__new__(ExecutionEngine)
    engine.settings = _settings()
    modifications = []

    class FakeBroker:
        async def modify_position(self, ticket, stop_loss=None, take_profit=None):
            modifications.append((ticket, stop_loss, take_profit))
            return SimpleNamespace(tp=take_profit)

    engine.broker = FakeBroker()
    record = SimpleNamespace(
        trade_id="legacy-radar-manually-tightened",
        direction=TradeDirection.BUY,
        entry_price=3600.0,
        stop_loss=3595.0,
        take_profit=3615.0,
        status=TradeStatus.OPEN,
        metadata={
            "reasoning": "Deterministic Strategy Brain S04 from a completed H1 XAUUSD bar",
            "timeframe": "M5",
            "initial_stop_loss": 3595.0,
            "initial_risk_distance": 5.0,
            "digits": 2,
        },
    )
    # The broker TP was manually tightened to 1R; it takes precedence over
    # the older 3R TP retained in the journal record.
    position = SimpleNamespace(ticket=773, type="buy", price_open=3600.0, sl=3595.0, tp=3605.0)
    quote = BrokerPrice("XAUUSD", 3602.0, 3602.2, 0.2, datetime.now(timezone.utc))

    updated = asyncio.run(engine._apply_strategy_target_horizon(position, record, quote))

    assert updated is None
    assert modifications == []
    assert record.take_profit == 3615.0
    assert position.tp == 3605.0


def test_legacy_radar_position_is_closed_when_recalibrated_target_already_crossed():
    engine = object.__new__(ExecutionEngine)
    engine.settings = _settings()
    close_calls = []

    async def close_position(trade_id, reason):
        close_calls.append((trade_id, reason))
        return SimpleNamespace(status=TradeStatus.CLOSED, trade_id=trade_id)

    engine.close_position = close_position
    record = SimpleNamespace(
        trade_id="legacy-radar-target-crossed",
        direction=TradeDirection.SELL,
        entry_price=3600.0,
        stop_loss=3605.0,
        take_profit=3585.0,
        status=TradeStatus.OPEN,
        metadata={
            "reasoning": "Deterministic Strategy Brain CB08 SELL from a completed H1 XAUUSD bar",
            "timeframe": "M15",
            "initial_stop_loss": 3605.0,
            "initial_risk_distance": 5.0,
            "digits": 2,
        },
    )
    position = SimpleNamespace(ticket=772, type="sell", price_open=3600.0, sl=3605.0, tp=3585.0)
    quote = BrokerPrice("XAUUSD", 3590.5, 3590.7, 0.2, datetime.now(timezone.utc))

    closed = asyncio.run(engine._apply_strategy_target_horizon(position, record, quote))

    assert closed.status == TradeStatus.CLOSED
    assert close_calls == [(
        "legacy-radar-target-crossed",
        "timeframe_target_already_reached_after_target_recalibration",
    )]


def test_strategy_radar_time_horizons_are_finite_by_timeframe():
    engine = object.__new__(ExecutionEngine)
    engine.settings = _settings()
    now = datetime.now(timezone.utc)
    limits = {
        "M5": 90.0,
        "M15": 240.0,
        "H1": 720.0,
        "H4": 2160.0,
    }

    for timeframe, limit_minutes in limits.items():
        record = SimpleNamespace(
            metadata={
                "strategy_radar_managed": True,
                "timeframe": timeframe,
            },
            filled_at=now - timedelta(minutes=limit_minutes - 1.0),
            created_at=now - timedelta(minutes=limit_minutes - 1.0),
        )
        assert engine._strategy_time_horizon_reason(record, now) is None

        record.filled_at = now - timedelta(minutes=limit_minutes + 1.0)
        record.created_at = record.filled_at
        assert engine._strategy_time_horizon_reason(record, now) == (
            f"strategy_time_horizon_exit_{timeframe.lower()}_{int(limit_minutes)}m"
        )


def test_strategy_time_horizon_does_not_expire_manual_positions_or_when_disabled():
    engine = object.__new__(ExecutionEngine)
    now = datetime.now(timezone.utc)
    old_time = now - timedelta(days=30)
    manual = SimpleNamespace(
        metadata={},
        filled_at=old_time,
        created_at=old_time,
    )
    engine.settings = _settings()
    assert engine._strategy_time_horizon_reason(manual, now) is None

    radar = SimpleNamespace(
        metadata={"strategy_radar_managed": True, "timeframe": "H1"},
        filled_at=old_time,
        created_at=old_time,
    )
    engine.settings = _settings(autonomous_demo_max_hold_minutes_h1=0.0)
    assert engine._strategy_time_horizon_reason(radar, now) is None


def test_target_approach_capture_recognizes_legacy_radar_journal_reasoning():
    engine = object.__new__(ExecutionEngine)
    engine.settings = _settings(
        autonomous_demo_tp_near_target_r=0.10,
        autonomous_demo_tp_reversal_r=0.15,
    )
    record = SimpleNamespace(
        direction=TradeDirection.BUY,
        entry_price=3600.0,
        stop_loss=3595.0,
        take_profit=3610.0,
        metadata={
            "reasoning": "Deterministic Strategy Brain S04 BUY from a completed H1 XAUUSD bar",
            "initial_risk_distance": 5.0,
        },
    )
    position = SimpleNamespace(price_open=3600.0, sl=3595.0, tp=3610.0, type="buy")
    near_quote = BrokerPrice("XAUUSD", 3609.60, 3609.80, 0.20, datetime.now(timezone.utc))
    reversal_quote = BrokerPrice("XAUUSD", 3608.50, 3608.70, 0.20, datetime.now(timezone.utc))

    assert engine._target_approach_reversal_reason(position, record, near_quote) is None
    assert record.metadata["target_capture_near_seen"] is True
    assert engine._target_approach_reversal_reason(position, record, reversal_quote) == (
        "near_take_profit_reversal_profit_capture"
    )


def test_target_approach_capture_ignores_non_radar_positions():
    engine = object.__new__(ExecutionEngine)
    engine.settings = _settings()
    record = SimpleNamespace(
        direction=TradeDirection.BUY,
        entry_price=3600.0,
        stop_loss=3595.0,
        take_profit=3610.0,
        metadata={},
    )
    position = SimpleNamespace(price_open=3600.0, sl=3595.0, tp=3610.0, type="buy")
    quote = BrokerPrice("XAUUSD", 3609.60, 3609.80, 0.20, datetime.now(timezone.utc))
    assert engine._target_approach_reversal_reason(position, record, quote) is None


def test_zero_daily_loss_percentage_disables_daily_loss_gate():
    settings = _settings(max_drawdown_pct=0.0, max_daily_loss_pct=0.0)
    account = _demo_account()
    allowed, reason = RiskEngine(settings).can_trade_today(
        account=account,
        daily_loss_usd=900.0,
        peak_equity=account.equity,
    )
    assert allowed is True
    assert reason is None


class _MemoryJournal:
    def __init__(self, state=None):
        self.state = state or {}

    def get_state(self, key, default=None):
        return self.state.get(key, default)


def test_strategy_brain_entry_does_not_require_ai_news_assessment():
    now = datetime.now(timezone.utc)
    proposal, reason = build_strategy_radar_proposal(
        candidate=_candidate(),
        account=_demo_account(),
        spec=_spec(),
        price=BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now),
        settings=_settings(),
        now=now,
    )
    assert reason is None and proposal is not None
    assert news_blackout_reason(
        proposal=proposal,
        journal=_MemoryJournal(),
        settings=_settings(),
        now=now,
    ) is None


def test_manual_news_blackout_still_blocks_strategy_brain_entry():
    now = datetime.now(timezone.utc)
    proposal, reason = build_strategy_radar_proposal(
        candidate=_candidate(),
        account=_demo_account(),
        spec=_spec(),
        price=BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now),
        settings=_settings(),
        now=now,
    )
    assert reason is None and proposal is not None
    journal = _MemoryJournal({
        "xau_news_blackout": {
            "active": True,
            "event": "manual test blackout",
            "until": (now + timedelta(minutes=5)).isoformat(),
        }
    })
    assert news_blackout_reason(
        proposal=proposal,
        journal=journal,
        settings=_settings(),
        now=now,
    ) is not None


def test_runner_submits_fresh_triggered_candidate_without_calling_groq(monkeypatch):
    now = datetime.now(timezone.utc)
    candidate = _candidate()
    candidate["source_bar_at"] = now.isoformat()
    candidate["event_key"] = "S04|sell|H1|integration|TRIGGERED"
    brain = {
        "candidates": [candidate],
        "data_coverage": {"H1": {"ready": True}},
        "scanner_health": {
            "status": "healthy",
            "last_scan_at": now.isoformat(),
            "last_fetch_at": {"H1": now.isoformat()},
        },
    }

    class MemoryJournal:
        def __init__(self):
            self.state = {"xau_strategy_brain_state": brain}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def account_state_key(self, prefix, account):
            return f"{prefix}:account:{account.login}"

        def save_proposal(self, proposal):
            self.state[f"proposal:{proposal.proposal_id}"] = proposal

    class FakeBroker:
        async def get_positions(self, symbol=None):
            return []

        async def get_orders(self, symbol=None):
            return []

        async def get_account(self):
            return _demo_account()

        async def get_price(self, symbol):
            return BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now)

        async def get_instrument_spec(self, symbol):
            return _spec()

    class FakeExecution:
        def __init__(self):
            self.calls = []

        async def execute_proposal(self, proposal, account, daily_loss_usd):
            self.calls.append(proposal)
            return SimpleNamespace(
                trade_id="demo-trade-001",
                symbol="XAUUSD",
                direction=TradeDirection.SELL,
                status=TradeStatus.OPEN,
                entry_price=3601.00,
                stop_loss=3626.16,
                take_profit=3525.52,
                position_size_lots=0.01,
                risk_amount_usd=25.16,
                broker_order_id="99001",
                rejection_reason=None,
            )

    monkeypatch.setattr("gie.trading.runner.record_activity", lambda *args, **kwargs: None)
    trader = object.__new__(AutonomousTrader)
    trader.settings = _settings()
    trader.journal = MemoryJournal()
    trader.broker = FakeBroker()
    trader.execution = FakeExecution()
    trader.status = RunnerStatus()
    trader.poll_seconds = 10.0

    cycle = {"proposals": [], "executions": []}
    result = asyncio.run(
        trader._execute_strategy_radar_candidates(
            account=_demo_account(),
            daily_loss_usd=0.0,
            now=now,
            cycle_summary=cycle,
        )
    )

    assert result["status"] == "opened"
    assert result["orders_submitted"] is True
    assert result["groq_required"] is False
    assert len(trader.execution.calls) == 1
    assert trader.execution.calls[0].approved_by == "autonomous_strategy_brain"
    assert abs(trader.execution.calls[0].risk_reward_ratio - 2.0) <= 1e-9
    assert trader.status.trades_executed == 1
    assert trader.journal.get_state("ai_session_trade_ids") == ["demo-trade-001"]


def test_runner_executes_all_distinct_triggered_strategies_with_unlimited_demo_capacity(monkeypatch):
    now = datetime.now(timezone.utc)
    first = _candidate()
    first["source_bar_at"] = now.isoformat()
    first["event_key"] = "S04|sell|H1|multi-1|TRIGGERED"

    second = _candidate()
    second["strategy_id"] = "S07"
    second["strategy"] = "Order-block retest + structure break proxy"
    second["source_bar_at"] = now.isoformat()
    second["event_key"] = "S07|sell|H1|multi-2|TRIGGERED"

    third = _candidate()
    third["strategy_id"] = "S02"
    third["strategy"] = "200 EMA slope + 50 EMA pullback"
    third["timeframe"] = "H4"
    third["source_bar_at"] = now.isoformat()
    third["event_key"] = "S02|sell|H4|multi-3|TRIGGERED"

    brain = {
        "candidates": [first, second, third],
        "data_coverage": {
            "H1": {"ready": True},
            "H4": {"ready": True},
        },
        "scanner_health": {
            "status": "healthy",
            "last_scan_at": now.isoformat(),
            "last_fetch_at": {"H1": now.isoformat(), "H4": now.isoformat()},
        },
    }

    class MemoryJournal:
        def __init__(self):
            self.state = {"xau_strategy_brain_state": brain}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def account_state_key(self, prefix, account):
            return f"{prefix}:account:{account.login}"

        def save_proposal(self, proposal):
            self.state[f"proposal:{proposal.proposal_id}"] = proposal

    class FakeBroker:
        def __init__(self):
            self.positions = []

        async def get_positions(self, symbol=None):
            return list(self.positions)

        async def get_orders(self, symbol=None):
            return []

        async def get_account(self):
            return _demo_account()

        async def get_price(self, symbol):
            return BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now)

        async def get_instrument_spec(self, symbol):
            return _spec()

    class FakeExecution:
        def __init__(self, broker):
            self.broker = broker
            self.calls = []

        async def execute_proposal(self, proposal, account, daily_loss_usd):
            self.calls.append(proposal)
            ticket = f"multi-{len(self.calls)}"
            self.broker.positions.append(
                SimpleNamespace(symbol="XAUUSD", ticket=ticket)
            )
            return SimpleNamespace(
                trade_id=f"demo-{ticket}",
                symbol="XAUUSD",
                direction=proposal.direction,
                status=TradeStatus.OPEN,
                entry_price=proposal.entry_price,
                stop_loss=proposal.stop_loss,
                take_profit=proposal.take_profit,
                position_size_lots=proposal.position_size_lots,
                risk_amount_usd=proposal.risk_amount_usd,
                broker_order_id=ticket,
                rejection_reason=None,
            )

    monkeypatch.setattr("gie.trading.runner.record_activity", lambda *args, **kwargs: None)
    trader = object.__new__(AutonomousTrader)
    trader.settings = _settings()
    trader.journal = MemoryJournal()
    trader.broker = FakeBroker()
    trader.execution = FakeExecution(trader.broker)
    trader.status = RunnerStatus()
    trader.poll_seconds = 1.0

    cycle = {"proposals": [], "executions": []}
    result = asyncio.run(
        trader._execute_strategy_radar_candidates(
            account=_demo_account(),
            daily_loss_usd=0.0,
            now=now,
            cycle_summary=cycle,
        )
    )

    assert result["status"] == "multiple_opened"
    assert result["opened_count"] == 3
    assert result["orders_submitted"] is True
    assert result["open_positions_after_scan"] == 3
    assert result["capacity_reached"] is False
    assert len(trader.execution.calls) == 3
    assert {p.technical_signal.source for p in trader.execution.calls} == {"strategy_brain"}
    assert all(1.5 - 1e-9 <= p.risk_reward_ratio <= 2.5 + 1e-9 for p in trader.execution.calls)
    events = trader.journal.get_state("xau_strategy_brain_execution_events:account:8139")
    assert events[first["event_key"]]["status"] == "opened"
    assert events[second["event_key"]]["status"] == "opened"
    assert events[third["event_key"]]["status"] == "opened"
    assert result["capacity_waiting_count"] == 0
    assert result["capacity_waiting"] == []
    assert trader.status.strategy_brain["capacity_waiting_count"] == 0


def test_autonomous_strategy_radar_uses_one_second_poll_interval(monkeypatch, tmp_path):
    monkeypatch.setenv("BULLIONYX_ENABLE_AUTONOMOUS_DEMO", "true")
    settings = _settings(autonomous_poll_seconds=10.0)
    settings.data_dir = tmp_path

    class MinimalJournal:
        def get_state(self, key, default=None):
            return default

    trader = AutonomousTrader(
        broker=object(),
        journal=MinimalJournal(),
        auto_execute=True,
        settings=settings,
    )
    assert trader.poll_seconds == 1.0
    assert trader.status.scan_interval_seconds == 1.0
    assert trader.status.max_concurrent_positions is None


def test_runner_retries_same_fresh_radar_event_after_history_sync_recovers(monkeypatch):
    now = datetime.now(timezone.utc)
    candidate = _candidate()
    candidate["source_bar_at"] = now.isoformat()
    candidate["event_key"] = "S04|sell|H1|sync-retry|TRIGGERED"
    brain = {
        "candidates": [candidate],
        "data_coverage": {"H1": {"ready": True}},
        "scanner_health": {
            "status": "healthy",
            "last_scan_at": now.isoformat(),
            "last_fetch_at": {"H1": now.isoformat()},
        },
    }

    class MemoryJournal:
        def __init__(self):
            self.state = {"xau_strategy_brain_state": brain}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def account_state_key(self, prefix, account):
            return f"{prefix}:account:{account.login}"

        def save_proposal(self, proposal):
            self.state[f"proposal:{proposal.proposal_id}"] = proposal

    class FakeBroker:
        current_time = now

        async def get_positions(self, symbol=None):
            return []

        async def get_orders(self, symbol=None):
            return []

        async def get_account(self):
            return _demo_account()

        async def get_price(self, symbol):
            return BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, self.current_time)

        async def get_instrument_spec(self, symbol):
            return _spec()

    class FakeExecution:
        def __init__(self):
            self.calls = 0

        async def execute_proposal(self, proposal, account, daily_loss_usd):
            self.calls += 1
            return SimpleNamespace(
                trade_id=f"sync-block-{self.calls}",
                symbol="XAUUSD",
                direction=TradeDirection.SELL,
                status=TradeStatus.REJECTED_RISK,
                entry_price=proposal.entry_price,
                stop_loss=proposal.stop_loss,
                take_profit=proposal.take_profit,
                position_size_lots=proposal.position_size_lots,
                risk_amount_usd=proposal.risk_amount_usd,
                broker_order_id=None,
                rejection_reason=(
                    "MT5 history reconciliation is degraded; new entries are blocked "
                    "until unresolved positions are reconciled (2 unresolved)."
                ),
            )

    monkeypatch.setattr("gie.trading.runner.record_activity", lambda *args, **kwargs: None)
    trader = object.__new__(AutonomousTrader)
    trader.settings = _settings()
    trader.journal = MemoryJournal()
    trader.broker = FakeBroker()
    trader.execution = FakeExecution()
    trader.status = RunnerStatus()
    trader.poll_seconds = 10.0

    async def attempt(at):
        trader.broker.current_time = at
        return await trader._execute_strategy_radar_candidates(
            account=_demo_account(),
            daily_loss_usd=0.0,
            now=at,
            cycle_summary={"proposals": [], "executions": []},
        )

    first = asyncio.run(attempt(now))
    # The multi-candidate radar now returns an aggregate batch status; inspect
    # the per-order result for the exact simulated execution rejection.
    assert first["status"] == "candidate_rejected"
    assert first["executions"][0]["status"] == TradeStatus.REJECTED_RISK.value
    assert trader.execution.calls == 1

    blocked = asyncio.run(attempt(now + timedelta(seconds=30)))
    assert blocked["status"] == "no_fresh_unattempted_trigger"
    assert trader.execution.calls == 1

    retried = asyncio.run(attempt(now + timedelta(seconds=61)))
    assert retried["status"] == "candidate_rejected"
    assert retried["executions"][0]["status"] == TradeStatus.REJECTED_RISK.value
    assert trader.execution.calls == 2
    event_state = trader.journal.get_state(
        "xau_strategy_brain_execution_events:account:8139"
    )
    assert event_state[candidate["event_key"]]["status"] == "waiting_for_mt5_history_sync"



def test_dedicated_radar_poller_repeats_until_stop_requested():
    trader = object.__new__(AutonomousTrader)
    trader.poll_seconds = 0.1
    trader._stop_event = asyncio.Event()
    calls = []

    async def fake_scan():
        calls.append(len(calls) + 1)
        if len(calls) >= 2:
            trader._stop_event.set()

    trader._scan_strategy_brain = fake_scan

    asyncio.run(trader._strategy_radar_poll_loop())

    assert calls == [1, 2]


def test_runner_status_exposes_observed_scan_and_cycle_timing():
    status = RunnerStatus(
        scan_interval_seconds=1.0,
        actual_scan_interval_seconds=1.02,
        last_scan_duration_seconds=0.18,
        radar_scan_count=24,
        actual_cycle_interval_seconds=3.1,
        last_cycle_duration_seconds=2.9,
    )

    payload = status.to_dict()

    assert payload["scan_interval_seconds"] == 1.0
    assert payload["actual_scan_interval_seconds"] == 1.02
    assert payload["last_scan_duration_seconds"] == 0.18
    assert payload["radar_scan_count"] == 24
    assert payload["actual_cycle_interval_seconds"] == 3.1
    assert payload["last_cycle_duration_seconds"] == 2.9


    
def test_capacity_waiting_trigger_retries_when_a_position_slot_frees(monkeypatch):
    now = datetime.now(timezone.utc)
    candidate = _candidate()
    candidate["source_bar_at"] = now.isoformat()
    candidate["event_key"] = "S04|sell|H1|capacity-retry|TRIGGERED"
    brain = {
        "candidates": [candidate],
        "data_coverage": {"H1": {"ready": True}},
        "scanner_health": {
            "status": "healthy",
            "last_scan_at": now.isoformat(),
            "last_fetch_at": {"H1": now.isoformat()},
        },
    }

    class MemoryJournal:
        def __init__(self):
            self.state = {"xau_strategy_brain_state": brain}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def account_state_key(self, prefix, account):
            return f"{prefix}:account:{account.login}"

        def save_proposal(self, proposal):
            self.state[f"proposal:{proposal.proposal_id}"] = proposal

    class FakeBroker:
        def __init__(self):
            self.positions = [
                SimpleNamespace(symbol="XAUUSD", ticket="existing-1"),
                SimpleNamespace(symbol="XAUUSD", ticket="existing-2"),
            ]
            self.current_time = now

        async def get_positions(self, symbol=None):
            return list(self.positions)

        async def get_orders(self, symbol=None):
            return []

        async def get_account(self):
            return _demo_account()

        async def get_price(self, symbol):
            return BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, self.current_time)

        async def get_instrument_spec(self, symbol):
            return _spec()

    class FakeExecution:
        def __init__(self, broker):
            self.broker = broker
            self.calls = []

        async def execute_proposal(self, proposal, account, daily_loss_usd):
            self.calls.append(proposal)
            self.broker.positions.append(
                SimpleNamespace(symbol="XAUUSD", ticket="new-entry")
            )
            return SimpleNamespace(
                trade_id="capacity-retry-trade",
                symbol="XAUUSD",
                direction=proposal.direction,
                status=TradeStatus.OPEN,
                entry_price=proposal.entry_price,
                stop_loss=proposal.stop_loss,
                take_profit=proposal.take_profit,
                position_size_lots=proposal.position_size_lots,
                risk_amount_usd=proposal.risk_amount_usd,
                broker_order_id="capacity-retry-order",
                rejection_reason=None,
            )

    monkeypatch.setattr("gie.trading.runner.record_activity", lambda *args, **kwargs: None)
    trader = object.__new__(AutonomousTrader)
    trader.settings = _settings()
    # Keep one explicit finite-capacity regression case. The autonomous demo
    # profile itself now uses zero for unlimited position-count capacity.
    trader.settings.max_simultaneous_positions = 2
    trader.settings.max_positions_per_symbol = 2
    trader.journal = MemoryJournal()
    trader.broker = FakeBroker()
    trader.execution = FakeExecution(trader.broker)
    trader.status = RunnerStatus()
    trader.poll_seconds = 1.0

    async def attempt(at):
        trader.broker.current_time = at
        return await trader._execute_strategy_radar_candidates(
            account=_demo_account(),
            daily_loss_usd=0.0,
            now=at,
            cycle_summary={"proposals": [], "executions": []},
        )

    waiting = asyncio.run(attempt(now))
    events = trader.journal.get_state("xau_strategy_brain_execution_events:account:8139")
    assert waiting["status"] == "position_capacity_reached"
    assert waiting["capacity_waiting_count"] == 1
    assert events[candidate["event_key"]]["status"] == "waiting_for_position_capacity"
    assert trader.status.strategy_brain["capacity_waiting_count"] == 1
    assert trader.execution.calls == []

    # One of the two open positions closes while the original H1 trigger is fresh.
    trader.broker.positions.pop()
    opened = asyncio.run(attempt(now + timedelta(seconds=2)))

    assert opened["status"] == "opened"
    assert opened["opened_count"] == 1
    assert len(trader.execution.calls) == 1
    assert trader.journal.get_state(
        "xau_strategy_brain_execution_events:account:8139"
    )[candidate["event_key"]]["status"] == "opened"


def test_strategy_radar_prefers_point_one_lot_when_live_risk_and_margin_allow_it():
    now = datetime.now(timezone.utc)
    account = _demo_account()
    account.balance = 10000.0
    account.equity = 10000.0
    account.free_margin = 10000.0
    price = BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now)

    proposal, reason = build_strategy_radar_proposal(
        candidate=_candidate(),
        account=account,
        spec=_spec(),
        price=price,
        settings=_settings(),
        now=now,
    )

    assert reason is None
    assert proposal is not None
    assert proposal.position_size_lots >= 0.10
    assert proposal.risk_amount_usd <= account.balance * 0.03
    assert "preferred_min_volume_met=True" in proposal.evidence


def test_risk_engine_does_not_enforce_position_count_when_demo_limits_are_zero():
    now = datetime.now(timezone.utc)
    settings = _settings()
    assert settings.max_simultaneous_positions == 0
    assert settings.max_positions_per_symbol == 0
    proposal, reason = build_strategy_radar_proposal(
        candidate=_candidate(),
        account=_demo_account(),
        spec=_spec(),
        price=BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, now),
        settings=settings,
        now=now,
    )
    assert reason is None and proposal is not None
    existing_positions = [
        SimpleNamespace(
            symbol="XAUUSD", volume=0.001, price_open=3600.0, price_current=3600.0
        )
        for _ in range(8)
    ]
    checked = RiskEngine(settings).check_proposal(
        proposal,
        _demo_account(),
        positions=existing_positions,
        spec=_spec(),
        spread_points=15.0,
    )
    assert checked.passed, checked.violations
    assert checked.open_positions_count == 8
    assert checked.max_positions == 0


def test_runner_reprices_fresh_radar_event_after_confirmed_slippage_rejection(monkeypatch):
    now = datetime.now(timezone.utc)
    candidate = _candidate()
    candidate["source_bar_at"] = now.isoformat()
    candidate["event_key"] = "S04|sell|H1|market-reprice|TRIGGERED"
    brain = {
        "candidates": [candidate],
        "data_coverage": {"H1": {"ready": True}},
        "scanner_health": {
            "status": "healthy",
            "last_scan_at": now.isoformat(),
            "last_fetch_at": {"H1": now.isoformat()},
        },
    }

    class MemoryJournal:
        def __init__(self):
            self.state = {"xau_strategy_brain_state": brain}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def account_state_key(self, prefix, account):
            return f"{prefix}:account:{account.login}"

        def save_proposal(self, proposal):
            self.state[f"proposal:{proposal.proposal_id}"] = proposal

    class FakeBroker:
        current_time = now

        async def get_positions(self, symbol=None):
            return []

        async def get_orders(self, symbol=None):
            return []

        async def get_account(self):
            return _demo_account()

        async def get_price(self, symbol):
            return BrokerPrice("XAUUSD", 3601.00, 3601.15, 0.15, self.current_time)

        async def get_instrument_spec(self, symbol):
            return _spec()

    class FakeExecution:
        def __init__(self):
            self.calls = 0

        async def execute_proposal(self, proposal, account, daily_loss_usd):
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(
                    trade_id="no-fill-1",
                    symbol="XAUUSD",
                    direction=TradeDirection.SELL,
                    status=TradeStatus.REJECTED_RISK,
                    entry_price=proposal.entry_price,
                    stop_loss=proposal.stop_loss,
                    take_profit=proposal.take_profit,
                    position_size_lots=proposal.position_size_lots,
                    risk_amount_usd=proposal.risk_amount_usd,
                    broker_order_id=None,
                    rejection_reason=(
                        "Slippage 68.0 adverse points exceeds maximum 10.0; "
                        "No order was sent."
                    ),
                )
            return SimpleNamespace(
                trade_id="opened-after-reprice",
                symbol="XAUUSD",
                direction=TradeDirection.SELL,
                status=TradeStatus.OPEN,
                entry_price=proposal.entry_price,
                stop_loss=proposal.stop_loss,
                take_profit=proposal.take_profit,
                position_size_lots=proposal.position_size_lots,
                risk_amount_usd=proposal.risk_amount_usd,
                broker_order_id="99002",
                rejection_reason=None,
            )

    monkeypatch.setattr("gie.trading.runner.record_activity", lambda *args, **kwargs: None)
    trader = object.__new__(AutonomousTrader)
    trader.settings = _settings()
    trader.journal = MemoryJournal()
    trader.broker = FakeBroker()
    trader.execution = FakeExecution()
    trader.status = RunnerStatus()
    trader.poll_seconds = 1.0

    async def attempt(at):
        trader.broker.current_time = at
        return await trader._execute_strategy_radar_candidates(
            account=_demo_account(),
            daily_loss_usd=0.0,
            now=at,
            cycle_summary={"proposals": [], "executions": []},
        )

    first = asyncio.run(attempt(now))
    assert first["status"] == "candidate_rejected"
    assert first["executions"][0]["status"] == TradeStatus.REJECTED_RISK.value
    events = trader.journal.get_state("xau_strategy_brain_execution_events:account:8139")
    assert events[candidate["event_key"]]["status"] == "waiting_for_market_reprice"
    assert trader.execution.calls == 1

    too_early = asyncio.run(attempt(now + timedelta(seconds=5)))
    assert too_early["status"] == "no_fresh_unattempted_trigger"
    assert trader.execution.calls == 1

    retried = asyncio.run(attempt(now + timedelta(seconds=11)))
    assert retried["status"] == "opened"
    assert retried["orders_submitted"] is True
    assert trader.execution.calls == 2
    events = trader.journal.get_state("xau_strategy_brain_execution_events:account:8139")
    assert events[candidate["event_key"]]["status"] == "opened"
