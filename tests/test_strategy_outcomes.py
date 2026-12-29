from datetime import datetime, timedelta, timezone

import pytest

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
    assert state["open"][0]["risk_distance"] == 5.0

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
        state, [], bid=111.2, ask=111.3,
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
        state, [], bid=111.2, ask=111.3, now=now + timedelta(seconds=10)
    )
    summary = summarize_shadow_strategy_outcomes(state["closed"], min_sample_size=1)
    s06 = next(row for row in summary if row["strategy_id"] == "S06")
    assert s06["shadow_closed_candidates"] == 1
    assert s06["measurement"] == "shadow_candidate_R_not_realised_account_PnL"



def test_shadow_performance_exposes_profit_factor_for_candidate_ranking():
    from gie.trading.strategy_outcomes import summarize_shadow_strategy_outcomes
    from gie.trading.strategy_performance import rank_strategy_candidates

    rows = summarize_shadow_strategy_outcomes([
        {"strategy_id": "S06", "status": "closed", "pnl_r": 2.0, "max_adverse_r": 0.2, "max_favourable_r": 2.1},
        {"strategy_id": "S06", "status": "closed", "pnl_r": -1.0, "max_adverse_r": 1.0, "max_favourable_r": 0.4},
    ], min_sample_size=2)
    s06 = next(row for row in rows if row["strategy_id"] == "S06")
    assert s06["closed_trades"] == 2
    assert s06["profit_factor"] == 2.0

    ranked = rank_strategy_candidates(
        [{"strategy_id": "S06", "event_key": "candidate"}],
        {"S06": s06},
        min_sample_size=2,
    )
    assert ranked[0]["performance_evidence"]["state"] == "positive_observed_not_validated"



def test_candle_strategy_is_included_in_shadow_performance_summary():
    rows = summarize_shadow_strategy_outcomes([
        {"strategy_id": "CB01_PIN_BAR_M5", "status": "closed", "pnl_r": 2.0,
         "max_adverse_r": 0.2, "max_favourable_r": 2.1},
    ], min_sample_size=1)
    row = next(item for item in rows if item["strategy_id"] == "CB01_PIN_BAR_M5")
    assert row["closed_trades"] == 1
    assert row["timeframe"] == "M5"
    assert row["measurement"] == "shadow_candidate_R_not_realised_account_PnL"


def test_shadow_outcome_reanchors_levels_to_actual_entry_quote():
    now = datetime(2026, 12, 27, 10, 5, tzinfo=timezone.utc)
    state, summary = advance_strategy_outcomes(
        {},
        [_candidate(now)],
        bid=100.9,
        ask=101.0,
        now=now,
    )
    item = state["open"][0]
    # Reference entry=100, SL=95, TP=110. Actual BUY entry=101.
    assert item["entry_price"] == 101.0
    assert item["stop_loss"] == 96.0
    assert item["take_profit"] == 111.0
    assert item["risk_distance"] == 5.0
    assert summary["registered_this_update"] == 1


def test_shadow_outcome_skips_signal_already_at_expiry():
    now = datetime(2026, 12, 27, 10, 10, tzinfo=timezone.utc)
    candidate = _candidate(now)
    candidate["source_bar_at"] = (now - timedelta(minutes=10)).isoformat()
    state, summary = advance_strategy_outcomes(
        {},
        [candidate],
        bid=100.9,
        ask=101.0,
        now=now,
    )
    assert state["open"] == []
    assert summary["expired_signals_skipped"] == 1


    
def test_daily_shadow_candidate_survives_normal_four_day_weekend_gap():
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    source_at = now - timedelta(days=4)
    candidate = {
        "strategy_id": "S01",
        "strategy": "50/100 SMA crossover",
        "direction": "sell",
        "timeframe": "D1",
        "state": "TRIGGERED",
        "event_key": "S01|sell|D1|friday-close|TRIGGERED",
        "source_bar_at": source_at.isoformat(),
        "reference_entry": 3000.0,
        "reference_stop": 3020.0,
        "reference_target": 2940.0,
        "reference_risk_reward": 3.0,
        "rationale": "Daily setup from the last completed session.",
    }

    state, summary = advance_strategy_outcomes(
        {},
        [candidate],
        bid=2999.0,
        ask=2999.2,
        now=now,
    )

    assert summary["registered_this_update"] == 1
    assert state["open"][0]["strategy_id"] == "S01"
    assert state["open"][0]["expires_at"] > now.isoformat()


def test_s27_shadow_outcomes_manage_the_75_25_legs_independently():
    now = datetime(2026, 12, 29, 10, 5, tzinfo=timezone.utc)
    candidate = {
        "strategy_id": "S27",
        "strategy": "Expert Wager Daily Fibonacci Continuation",
        "direction": "buy",
        "timeframe": "M15",
        "state": "TRIGGERED",
        "event_key": "S27|daily-cycle|primary-entry",
        "source_bar_at": (now - timedelta(minutes=15)).isoformat(),
        "reference_entry": 100.0,
        "reference_stop": 95.0,
        "reference_target": 110.0,
        "reference_risk_reward": 2.0,
        "shadow_max_hold_seconds": 7 * 86400,
        "shadow_target_legs": [
            {
                "name": "first_75_percent_profit_leg",
                "volume_weight": 1.0,
                "stop_loss": 95.0,
                "take_profit": 107.5,
            },
            {
                "name": "second_25_percent_runner_leg",
                "volume_weight": 2.0,
                "stop_loss": 99.0,
                "take_profit": 110.0,
            },
        ],
    }

    state, summary = advance_strategy_outcomes(
        {}, [candidate], bid=100.9, ask=101.0, now=now
    )
    assert summary["registered_this_update"] == 1
    opened = state["open"][0]
    assert opened["strategy_id"] == "S27"
    assert opened["target_management_model"] == "two_leg_75_25_shadow"
    assert opened["shadow_target_legs"][0]["take_profit"] == 108.5
    assert opened["shadow_target_legs"][1]["take_profit"] == 111.0

    state, summary = advance_strategy_outcomes(
        state, [], bid=108.6, ask=108.7,
        now=now + timedelta(minutes=5),
    )
    assert summary["closed_this_update"] == 0
    assert state["open"][0]["shadow_target_legs"][0]["status"] == "closed"
    assert state["open"][0]["shadow_target_legs"][1]["status"] == "open"

    state, summary = advance_strategy_outcomes(
        state, [], bid=111.2, ask=111.3,
        now=now + timedelta(minutes=10),
    )
    assert summary["closed_this_update"] == 1
    closed = state["closed"][-1]
    assert closed["strategy_id"] == "S27"
    assert closed["exit_reason"] == "take_profit"
    assert closed["pnl_r"] == pytest.approx(27.0 / 7.0)
    assert [leg["status"] for leg in closed["shadow_target_legs"]] == ["closed", "closed"]
