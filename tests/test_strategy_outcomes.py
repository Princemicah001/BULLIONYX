from datetime import datetime, timedelta, timezone

from gie.trading.strategy_outcomes import (
    advance_strategy_outcomes,
    summarize_shadow_strategy_outcomes,
)


def _candidate(now, *, event_key="s06-event", direction="buy"):
    return {
        "strategy_id": "S06",
        "strategy": "Liquidity sweep + displacement + FVG",
        "direction": direction,
        "timeframe": "M5",
        "state": "TRIGGERED",
        "event_key": event_key,
        "source_bar_at": (now - timedelta(minutes=5)).isoformat(),
        "reference_entry": 100.0,
        "reference_stop": 95.0 if direction == "buy" else 105.0,
        "reference_target": 110.0 if direction == "buy" else 90.0,
        "reference_risk_reward": 2.0,
        "rationale": "Test setup",
    }


def test_registers_candidate_at_executable_quote_and_deduplicates():
    now = datetime(2026, 12, 27, 10, 5, tzinfo=timezone.utc)
    candidate = _candidate(now)
    state, summary = advance_strategy_outcomes(
        {}, [candidate], bid=100.9, ask=101.0, now=now
    )
    assert summary["registered_this_update"] == 1
    assert state["open"][0]["entry_price"] == 101.0
    assert state["open"][0]["risk_distance"] == 6.0

    state, summary = advance_strategy_outcomes(
        state, [candidate], bid=101.0, ask=101.1,
        now=now + timedelta(seconds=10),
    )
    assert summary["registered_this_update"] == 0
    assert len(state["open"]) == 1


def test_closes_shadow_candidate_at_take_profit_using_bid_for_buy():
    now = datetime(2026, 12, 27, 10, 5, tzinfo=timezone.utc)
    state, _ = advance_strategy_outcomes(
        {}, [_candidate(now)], bid=100.9, ask=101.0, now=now
    )
    state, summary = advance_strategy_outcomes(
        state, [], bid=110.2, ask=110.3,
        now=now + timedelta(seconds=10),
    )
    assert summary["closed_this_update"] == 1
    closed = state["closed"][-1]
    assert closed["exit_reason"] == "take_profit"
    assert closed["pnl_r"] > 1.0


def test_stale_quotes_do_not_register_or_advance_shadow_positions():
    now = datetime(2026, 12, 27, 10, 5, tzinfo=timezone.utc)
    state, summary = advance_strategy_outcomes(
        {}, [_candidate(now)], bid=100.9, ask=101.0,
        now=now, quote_fresh=False,
    )
    assert state["open"] == []
    assert summary["tracking_paused_for_stale_quote"] is True


def test_time_expiry_closes_unresolved_candidate():
    now = datetime(2026, 12, 27, 10, 5, tzinfo=timezone.utc)
    state, _ = advance_strategy_outcomes(
        {}, [_candidate(now)], bid=100.9, ask=101.0, now=now
    )
    state, summary = advance_strategy_outcomes(
        state, [], bid=102.0, ask=102.1,
        now=now + timedelta(minutes=11),
    )
    assert summary["closed_this_update"] == 1
    assert state["closed"][-1]["exit_reason"] == "time_expiry"


def test_shadow_summary_is_separate_from_execution_pnl():
    now = datetime(2026, 12, 27, 10, 5, tzinfo=timezone.utc)
    state, _ = advance_strategy_outcomes(
        {}, [_candidate(now)], bid=100.9, ask=101.0, now=now
    )
    state, _ = advance_strategy_outcomes(
        state, [], bid=110.2, ask=110.3, now=now + timedelta(seconds=10)
    )
    summary = summarize_shadow_strategy_outcomes(state["closed"], min_sample_size=1)
    s06 = next(row for row in summary if row["strategy_id"] == "S06")
    assert s06["shadow_closed_candidates"] == 1
    assert s06["measurement"] == "shadow_candidate_R_not_realised_account_PnL"
