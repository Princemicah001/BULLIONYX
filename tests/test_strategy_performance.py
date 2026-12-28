from types import SimpleNamespace

from gie.trading.strategy_performance import (
    ATTRIBUTION_MODEL,
    build_strategy_performance,
    extract_strategy_ids,
    rank_strategy_candidates,
)


def _record(pnl, risk, evidence, *, status="closed", symbol="XAUUSD"):
    return SimpleNamespace(
        symbol=symbol,
        status=status,
        pnl_usd=pnl,
        risk_amount_usd=risk,
        metadata={"evidence": evidence},
    )


def test_extracts_only_stable_strategy_identifiers():
    assert extract_strategy_ids([
        "Strategy radar S06 Liquidity sweep",
        {"strategy_id": "S19"},
        "S06 repeated",
        "not S26",
    ]) == ["S06", "S19"]


def test_extracts_book_based_candle_strategy_identifiers():
    assert extract_strategy_ids([
        "candle candidate CB01_PIN_BAR_M5",
        {"strategy_id": "CB04_INSIDE_BREAKOUT_H1"},
        "CB03_INSIDE_FALSE_BREAK_M15",
    ]) == [
        "CB01_PIN_BAR_M5",
        "CB03_INSIDE_FALSE_BREAK_M15",
        "CB04_INSIDE_BREAKOUT_H1",
    ]


def test_context_attribution_tracks_book_candle_strategy_ids():
    rows = build_strategy_performance(
        [_record(12.0, 4.0, ["CB01_PIN_BAR_M5"])],
        min_sample_size=1,
    )
    row = next(item for item in rows if item["strategy_id"] == "CB01_PIN_BAR_M5")
    assert row["closed_trades"] == 1
    assert row["allocated_net_pnl_usd"] == 12.0


def test_context_attribution_splits_pnl_across_multiple_candidates():
    records = [
        _record(10.0, 5.0, ["Strategy radar candidate S06", "Strategy radar candidate S19"]),
        _record(-4.0, 4.0, ["Strategy radar candidate S06"]),
    ]
    rows = build_strategy_performance(records, min_sample_size=2)
    by_id = {row["strategy_id"]: row for row in rows}

    assert by_id["S06"]["closed_trades"] == 2
    assert by_id["S06"]["allocated_net_pnl_usd"] == 1.0
    assert by_id["S06"]["profit_factor"] == 1.25
    assert by_id["S06"]["expectancy_r"] == 0.5
    assert by_id["S06"]["attribution_model"] == ATTRIBUTION_MODEL

    assert by_id["S19"]["closed_trades"] == 1
    assert by_id["S19"]["allocated_net_pnl_usd"] == 5.0
    assert by_id["S19"]["sample_sufficient"] is False


def test_ignores_open_trades_and_non_gold_symbols():
    records = [
        _record(20.0, 5.0, ["S06"], status="open"),
        _record(20.0, 5.0, ["S06"], symbol="EURUSD"),
        _record(None, 5.0, ["S06"]),
    ]
    rows = build_strategy_performance(records)
    row = next(item for item in rows if item["strategy_id"] == "S06")
    assert row["closed_trades"] == 0
    assert row["performance_state"] == "no_attributed_outcomes"


def test_candidate_ranking_never_treats_small_sample_as_proven():
    candidates = [
        {"strategy_id": "S06", "source_bar_at": "2026-12-27T10:00:00+00:00"},
        {"strategy_id": "S19", "source_bar_at": "2026-12-27T10:05:00+00:00"},
    ]
    performance = {
        "S06": {"closed_trades": 2, "win_rate": 1.0, "expectancy_r": 3.0, "profit_factor": 9.0},
        "S19": {"closed_trades": 40, "win_rate": 0.55, "expectancy_r": 0.2, "profit_factor": 1.3},
    }

    ranked = rank_strategy_candidates(candidates, performance, min_sample_size=30)
    by_id = {item["strategy_id"]: item for item in ranked}
    assert by_id["S06"]["performance_evidence"]["state"] == "unproven"
    assert by_id["S06"]["performance_evidence"]["ranking_score"] == 50.0
    assert by_id["S19"]["performance_evidence"]["state"] == "positive_observed_not_validated"
    assert by_id["S19"]["performance_evidence"]["is_win_probability"] is False
