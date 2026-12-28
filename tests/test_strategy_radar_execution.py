from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from gie.config import Settings, apply_autonomous_demo_profile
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


def test_strategy_radar_creates_three_r_sell_proposal_without_ai():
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
    assert proposal.risk_reward_ratio >= 3.0
    assert abs(proposal.entry_price - proposal.stop_loss) > 0
    assert abs(proposal.entry_price - proposal.take_profit) >= (
        3.0 * abs(proposal.entry_price - proposal.stop_loss)
    )
    assert proposal.risk_amount_usd <= _demo_account().equity * 0.03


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
    assert trader.execution.calls[0].risk_reward_ratio >= 3.0
    assert trader.status.trades_executed == 1
    assert trader.journal.get_state("ai_session_trade_ids") == ["demo-trade-001"]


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
    assert first["status"] == "rejected_risk"
    assert trader.execution.calls == 1

    blocked = asyncio.run(attempt(now + timedelta(seconds=30)))
    assert blocked["status"] == "no_fresh_unattempted_trigger"
    assert trader.execution.calls == 1

    retried = asyncio.run(attempt(now + timedelta(seconds=61)))
    assert retried["status"] == "rejected_risk"
    assert trader.execution.calls == 2
    event_state = trader.journal.get_state(
        "xau_strategy_brain_execution_events:account:8139"
    )
    assert event_state[candidate["event_key"]]["status"] == "waiting_for_mt5_history_sync"
