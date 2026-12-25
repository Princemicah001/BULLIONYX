from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from gie.trading import strategy_brain as brain


def _bar(stamp, open_price=3000.0, high=3002.0, low=2998.0, close=3001.0, volume=100.0):
    return SimpleNamespace(
        timestamp=stamp,
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def test_catalogue_contains_25_stable_strategy_identifiers():
    assert len(brain.CATALOG) == 25
    assert len({item["id"] for item in brain.CATALOG}) == 25
    assert brain.CATALOG_BY_ID["S25"]["status"] == "context_only"


def test_scanner_excludes_forming_candle():
    now = datetime(2026, 12, 25, 12, 10, tzinfo=timezone.utc)
    # M5 candle opened at 12:05 has not completed at 12:10.
    candles = {"M5": [
        _bar(now - timedelta(minutes=10)),
        _bar(now - timedelta(minutes=4)),
    ]}
    result = brain.scan_strategy_brain(candles, now=now)
    assert result["data_coverage"]["M5"]["closed_bars"] == 1
    assert result["orders_submitted"] is False


def test_scanner_deduplicates_same_source_bar_transition(monkeypatch):
    now = datetime(2026, 12, 25, 12, 10, tzinfo=timezone.utc)
    source_bar = {
        "time": now - timedelta(minutes=5),
        "open": 3000.0,
        "high": 3005.0,
        "low": 2998.0,
        "close": 3004.0,
        "volume": 100.0,
    }
    candidate = {
        "strategy_id": "S06",
        "strategy": "Liquidity sweep + displacement + FVG",
        "direction": "buy",
        "timeframe": "M5",
        "state": "TRIGGERED",
        "source_bar_at": source_bar["time"].isoformat(),
        "reference_entry": 3002.0,
        "reference_stop": 2997.0,
        "reference_target": 3017.0,
        "reference_risk_reward": 3.0,
        "trigger_level": 3000.0,
        "rationale": "Test candidate.",
        "invalidation": "Break below 2997.",
        "data_source": "test",
        "is_order": False,
    }
    detail = {
        "coverage": {},
        "regime": {"label": "normal_realized_volatility", "risk_multiplier": 1.0},
        "notes": [],
    }
    monkeypatch.setattr(brain, "_detect", lambda *args: ([candidate], detail))

    first = brain.scan_strategy_brain({}, now=now)
    second = brain.scan_strategy_brain({}, previous_state=first, now=now)

    assert len(first["transitions"]) == 1
    assert first["transitions"][0]["transition"] == "IDLE->TRIGGERED"
    assert second["transitions"] == []
    assert second["candidates"][0]["is_order"] is False


def test_stale_candle_series_is_not_used_for_new_setups():
    now = datetime(2026, 12, 25, 12, 10, tzinfo=timezone.utc)
    old = _bar(now - timedelta(minutes=30))
    result = brain.scan_strategy_brain({"M5": [old]}, now=now)
    assert result["data_coverage"]["M5"]["closed_bars"] == 0
    assert result["orders_submitted"] is False



def test_daily_sma_50_100_crossover_emits_reference_candidate():
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    candles = []
    start = now - timedelta(days=106)
    for index in range(105):
        close = 3010.0 if index < 55 else 3000.0
        stamp = start + timedelta(days=index)
        candles.append(_bar(stamp, close - 0.1, close + 1.0, close - 1.0, close))
    last_stamp = start + timedelta(days=105)
    candles.append(_bar(last_stamp, 3000.0, 3301.0, 2999.0, 3300.0))

    result = brain.scan_strategy_brain({"D1": candles}, now=now)

    s01 = [item for item in result["candidates"] if item["strategy_id"] == "S01"]
    assert len(s01) == 1
    assert s01[0]["direction"] == "buy"
    assert s01[0]["reference_stop"] < s01[0]["reference_entry"]
    assert s01[0]["reference_target"] > s01[0]["reference_entry"]
    assert s01[0]["is_order"] is False
