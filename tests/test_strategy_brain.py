from datetime import datetime, timedelta, timezone

from gie.trading import strategy_brain as brain


class _Bar(dict):
    """Normalized radar candle with attribute access for existing assertions."""

    def __getattr__(self, name):
        if name == "timestamp":
            return self["time"]
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _bar(stamp, open_price=3000.0, high=3002.0, low=2998.0, close=3001.0, volume=100.0):
    return _Bar(
        time=stamp,
        timestamp=stamp,
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def test_catalogue_contains_27_stable_strategy_identifiers():
    assert len(brain.CATALOG) == 27
    assert len({item["id"] for item in brain.CATALOG}) == 27
    assert brain.CATALOG_BY_ID["S25"]["status"] == "context_only"
    assert brain.CATALOG_BY_ID["S26"]["status"] == "active"
    assert brain.CATALOG_BY_ID["S27"]["status"] == "shadow_only"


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
    monkeypatch.setattr(brain, "_detect", lambda *args, **kwargs: ([candidate], detail))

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
    candles.append(_bar(last_stamp, 3000.0, 4001.0, 2999.0, 4000.0))

    result = brain.scan_strategy_brain({"D1": candles}, now=now)

    s01 = [item for item in result["candidates"] if item["strategy_id"] == "S01"]
    assert len(s01) == 1
    assert s01[0]["direction"] == "buy"
    assert s01[0]["reference_stop"] < s01[0]["reference_entry"]
    assert s01[0]["reference_target"] > s01[0]["reference_entry"]
    assert s01[0]["is_order"] is False



def test_daily_candles_survive_four_day_weekend_holiday_gap():
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    start = now - timedelta(days=213)
    candles = [
        _bar(start + timedelta(days=index))
        for index in range(210)
    ]

    result = brain.scan_strategy_brain({"D1": candles}, now=now)

    assert result["data_coverage"]["D1"]["closed_bars"] == 210
    assert result["strategy_evaluations"]["S14"]["data_ready"] is True
    assert result["strategy_evaluations"]["S01"]["data_ready"] is True


def test_daily_candles_older_than_holiday_grace_are_rejected():
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    old = _bar(now - timedelta(days=6))

    result = brain.scan_strategy_brain({"D1": [old]}, now=now)

    assert result["data_coverage"]["D1"]["closed_bars"] == 0
    assert result["strategy_evaluations"]["S14"]["state"] == "DATA_UNAVAILABLE"


def test_strategy_evaluations_report_per_rule_data_gaps_and_inactive_rules():
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)

    result = brain.scan_strategy_brain({}, now=now)

    assert result["strategy_evaluations"]["S04"]["state"] == "DATA_UNAVAILABLE"
    assert result["strategy_evaluations"]["S04"]["missing_data"]["H1"] == {
        "required": 205,
        "available": 0,
    }
    assert result["strategy_evaluations"]["S13"]["state"] == "RESEARCH_ONLY"
    assert result["strategy_evaluations"]["S15"]["state"] == "DATA_DEPENDENT"


def test_s04_only_triggers_when_ema_alignment_is_newly_established():
    now = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)
    candles = [
        _bar(now - timedelta(hours=240 - index))
        for index in range(239)
    ]
    candles.append(_bar(
        now - timedelta(hours=1),
        open_price=3000.0,
        high=3001.0,
        low=2989.0,
        close=2990.0,
    ))

    first = brain.scan_strategy_brain({"H1": candles}, now=now)
    first_s04 = next(
        item for item in first["candidates"] if item["strategy_id"] == "S04"
    )
    assert first_s04["direction"] == "sell"
    assert first_s04["rationale"].startswith("H1 price and EMAs have newly aligned")

    next_bar = _bar(
        now,
        open_price=2990.0,
        high=2991.0,
        low=2988.0,
        close=2989.0,
    )
    second = brain.scan_strategy_brain(
        {"H1": candles + [next_bar]},
        previous_state=first,
        now=now + timedelta(hours=1),
    )
    second_s04 = next(
        item for item in second["candidates"] if item["strategy_id"] == "S04"
    )

    assert second_s04["event_key"] == first_s04["event_key"]
    assert (
        second["strategy_evaluations"]["S04"]["evaluation_key"]
        == first["strategy_evaluations"]["S04"]["evaluation_key"]
    )
    assert not any(
        item["strategy_id"] == "S04"
        and item["transition"].endswith("->TRIGGERED")
        for item in second["transitions"]
    )


    
def test_s26_detects_pullback_rejection_after_ema_alignment_is_established(monkeypatch):
    now = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)
    ema_values = {20: 3030.0, 50: 3020.0, 190: 3000.0}
    monkeypatch.setattr(brain, "_ema", lambda values, period: ema_values[period])
    monkeypatch.setattr(brain, "_atr", lambda bars, period=14: 10.0)
    h1 = [
        _bar(
            now - timedelta(hours=206 - index),
            open_price=3040.0, high=3044.0, low=3036.0, close=3041.0,
        )
        for index in range(204)
    ]
    # The prior bar pulled below EMA20 but held above EMA50. The latest
    # completed bar retests EMA20, rejects lower prices and closes back above.
    h1.append(_bar(
        now - timedelta(hours=2),
        open_price=3031.0, high=3036.0, low=3024.0, close=3026.0,
    ))
    h1.append(_bar(
        now - timedelta(hours=1),
        open_price=3035.0, high=3040.0, low=3025.0, close=3038.0,
    ))

    result = brain.scan_strategy_brain({"H1": h1}, now=now)
    s26 = next(
        item for item in result["candidates"] if item["strategy_id"] == "S26"
    )
    assert s26["state"] == "TRIGGERED"
    assert s26["direction"] == "buy"
    assert s26["reference_stop"] < s26["reference_entry"]
    assert result["strategy_evaluations"]["S26"]["state"] == "TRIGGERED"


def test_s07_arms_displacement_then_triggers_on_a_later_order_block_retest():
    now = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)
    h1 = [
        _bar(
            now - timedelta(hours=31 - index),
            open_price=3001.0, high=3004.0, low=2996.0, close=3000.0,
        )
        for index in range(29)
    ]
    # The last opposing candle defines the bullish order-block zone.
    h1.append(_bar(
        now - timedelta(hours=2),
        open_price=3010.0, high=3012.0, low=2990.0, close=3000.0,
    ))
    # This bar displaces through the preceding range. It must only arm S07.
    displacement = _bar(
        now - timedelta(hours=1),
        open_price=3005.0, high=3045.0, low=3004.0, close=3040.0,
    )
    h1.append(displacement)

    first = brain.scan_strategy_brain({"H1": h1}, now=now)
    armed = next(
        item for item in first["candidates"] if item["strategy_id"] == "S07"
    )
    assert armed["state"] == "ARMED"
    assert armed["setup"]["zone_low"] == 2990.0
    assert armed["setup"]["zone_high"] == 3012.0
    assert first["strategy_evaluations"]["S07"]["state"] == "ARMED"

    # A later completed H1 candle revisits the zone and closes bullishly above it.
    retest = _bar(
        now,
        open_price=3010.0, high=3022.0, low=3000.0, close=3018.0,
    )
    second = brain.scan_strategy_brain(
        {"H1": h1 + [retest]},
        previous_state=first,
        now=now + timedelta(hours=1),
    )
    triggered = next(
        item for item in second["candidates"] if item["strategy_id"] == "S07"
    )
    assert triggered["state"] == "TRIGGERED"
    assert triggered["direction"] == "buy"
    assert triggered["reference_stop"] < triggered["reference_entry"]
    assert any(
        item["strategy_id"] == "S07"
        and item["transition"] == "ARMED->TRIGGERED"
        for item in second["transitions"]
    )


def test_s07_preserves_armed_zone_when_same_displacement_bar_is_scanned_again():
    now = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)
    h1 = [
        _bar(
            now - timedelta(hours=31 - index),
            open_price=3001.0, high=3004.0, low=2996.0, close=3000.0,
        )
        for index in range(29)
    ]
    h1.append(_bar(
        now - timedelta(hours=2),
        open_price=3010.0, high=3012.0, low=2990.0, close=3000.0,
    ))
    h1.append(_bar(
        now - timedelta(hours=1),
        open_price=3005.0, high=3045.0, low=3004.0, close=3040.0,
    ))

    first = brain.scan_strategy_brain({"H1": h1}, now=now)
    second = brain.scan_strategy_brain(
        {"H1": h1},
        previous_state=first,
        now=now + timedelta(minutes=5),
    )
    first_setup = next(x for x in first["candidates"] if x["strategy_id"] == "S07")
    second_setup = next(x for x in second["candidates"] if x["strategy_id"] == "S07")

    assert first_setup["state"] == "ARMED"
    assert second_setup["state"] == "ARMED"
    assert second_setup["setup"] == first_setup["setup"]
    assert second_setup["setup_bars_elapsed"] == 0
    assert not any(
        x["strategy_id"] == "S07" and x["transition"] != "IDLE->ARMED"
        for x in second["transitions"]
    )


def test_s07_invalidates_an_order_block_when_a_completed_close_breaks_the_zone():
    now = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)
    h1 = [
        _bar(
            now - timedelta(hours=31 - index),
            open_price=3001.0, high=3004.0, low=2996.0, close=3000.0,
        )
        for index in range(29)
    ]
    h1.append(_bar(
        now - timedelta(hours=2),
        open_price=3010.0, high=3012.0, low=2990.0, close=3000.0,
    ))
    h1.append(_bar(
        now - timedelta(hours=1),
        open_price=3005.0, high=3045.0, low=3004.0, close=3040.0,
    ))
    first = brain.scan_strategy_brain({"H1": h1}, now=now)
    assert next(x for x in first["candidates"] if x["strategy_id"] == "S07")["state"] == "ARMED"

    invalidation = _bar(
        now, open_price=3000.0, high=3005.0, low=2978.0, close=2985.0,
    )
    second = brain.scan_strategy_brain(
        {"H1": h1 + [invalidation]},
        previous_state=first,
        now=now + timedelta(hours=1),
    )
    rejected = next(x for x in second["candidates"] if x["strategy_id"] == "S07")
    assert rejected["state"] == "REJECTED"
    assert rejected["reason_code"] == "ORDER_BLOCK_INVALIDATED"


def test_spread_gated_rules_report_blocked_spread_instead_of_no_setup():
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    m5 = [
        _bar(now - timedelta(minutes=5 * index))
        for index in range(70, 0, -1)
    ]
    d1 = [
        _bar(now - timedelta(days=2)),
        _bar(now - timedelta(days=1)),
    ]

    result = brain.scan_strategy_brain(
        {"M5": m5, "D1": d1},
        now=now,
        spread_price=0.50,
        max_scalp_spread_price=0.20,
    )

    assert result["strategy_evaluations"]["S19"]["state"] == "BLOCKED_SPREAD"
    assert result["strategy_evaluations"]["S19"]["data_ready"] is True
    assert "0.500" in result["strategy_evaluations"]["S19"]["reason"]
    assert "0.200" in result["strategy_evaluations"]["S19"]["reason"]


def test_daily_trigger_remains_eligible_after_normal_weekend_gap(monkeypatch):
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    source_at = now - timedelta(days=4)
    d1 = [
        _bar(source_at - timedelta(days=209 - index))
        for index in range(210)
    ]
    candidate = {
        "strategy_id": "S01",
        "strategy": "50/100 SMA crossover",
        "direction": "sell",
        "timeframe": "D1",
        "state": "TRIGGERED",
        "source_bar_at": source_at.isoformat(),
        "reference_entry": 3000.0,
        "reference_stop": 3020.0,
        "reference_target": 2940.0,
        "reference_risk_reward": 3.0,
        "rationale": "Daily crossover test.",
        "invalidation": "Above 3020.",
        "data_source": "MT5 broker XAUUSD completed OHLC",
        "is_order": False,
    }
    detail = {
        "coverage": {},
        "regime": {"label": "normal_realized_volatility", "risk_multiplier": 1.0},
        "notes": [],
    }
    monkeypatch.setattr(brain, "_detect", lambda *args, **kwargs: ([candidate], detail))

    result = brain.scan_strategy_brain({"D1": d1}, now=now)

    s01 = next(item for item in result["candidates"] if item["strategy_id"] == "S01")
    assert s01["state"] == "TRIGGERED"
    assert s01["source_bar_at"] == source_at.isoformat()
    assert result["strategy_evaluations"]["S01"]["data_ready"] is True



def test_no_setup_evaluation_key_advances_with_new_completed_bar():
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    m5 = [
        _bar(now - timedelta(minutes=5 * index))
        for index in range(70, 0, -1)
    ]

    first = brain.scan_strategy_brain({"M5": m5}, now=now)
    next_bar = _bar(
        now,
        open_price=3001.0,
        high=3003.0,
        low=2999.0,
        close=3002.0,
    )
    second = brain.scan_strategy_brain(
        {"M5": m5 + [next_bar]},
        previous_state=first,
        now=now + timedelta(minutes=5),
    )

    assert first["strategy_evaluations"]["S19"]["state"] == "NO_SETUP"
    assert second["strategy_evaluations"]["S19"]["state"] == "NO_SETUP"
    assert (
        first["strategy_evaluations"]["S19"]["evaluation_key"]
        != second["strategy_evaluations"]["S19"]["evaluation_key"]
    )



def test_timeframe_refresh_bucket_uses_mt5_server_utc_offset():
    h4_before = datetime(2026, 12, 28, 1, 59, tzinfo=timezone.utc)
    h4_after = datetime(2026, 12, 28, 2, 0, tzinfo=timezone.utc)

    # A UTC+2 broker starts a new H4 candle at 04:00 server time = 02:00 UTC.
    assert brain.timeframe_bucket(h4_before, "H4", 2.0) != brain.timeframe_bucket(
        h4_after, "H4", 2.0
    )
    # A UTC-only bucket would not notice this broker rollover.
    assert brain.timeframe_bucket(h4_before, "H4", 0.0) == brain.timeframe_bucket(
        h4_after, "H4", 0.0
    )

    d1_before = datetime(2026, 12, 28, 21, 59, tzinfo=timezone.utc)
    d1_after = datetime(2026, 12, 28, 22, 0, tzinfo=timezone.utc)
    assert brain.timeframe_bucket(d1_before, "D1", 2.0) != brain.timeframe_bucket(
        d1_after, "D1", 2.0
    )


    
def test_s11_only_triggers_on_first_m15_close_through_asian_range(monkeypatch):
    now = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
    start = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
    m15 = [
        _bar(
            start + timedelta(minutes=15 * index),
            open_price=3000.0,
            high=3005.0,
            low=2995.0,
            close=3000.0,
            volume=100.0,
        )
        for index in range(40)
    ]
    m15[-2] = _bar(
        m15[-2].timestamp, open_price=3004.0, high=3007.0,
        low=3003.0, close=3006.0, volume=100.0,
    )
    m15[-1] = _bar(
        m15[-1].timestamp, open_price=3004.0, high=3008.0,
        low=3003.0, close=3007.0, volume=200.0,
    )
    monkeypatch.setattr(brain, "_atr", lambda bars: 1.0)

    repeated_close, _ = brain._detect(
        {"M15": m15}, now, spread=0.10, max_scalp_spread=0.20
    )
    assert not any(item["strategy_id"] == "S11" for item in repeated_close)

    m15[-2] = _bar(
        m15[-2].timestamp, open_price=3000.0, high=3005.0,
        low=2995.0, close=3004.0, volume=100.0,
    )
    first_cross, _ = brain._detect(
        {"M15": m15}, now, spread=0.10, max_scalp_spread=0.20
    )
    assert any(
        item["strategy_id"] == "S11" and item["direction"] == "buy"
        for item in first_cross
    )


def test_s14_does_not_repeat_daily_entry_while_breakout_persists(monkeypatch):
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    d1 = [
        _bar(
            now - timedelta(days=205 - index),
            open_price=3000.0, high=3001.0, low=2999.0, close=3000.0,
        )
        for index in range(205)
    ]
    d1[-1] = _bar(
        now - timedelta(days=1),
        open_price=3000.0, high=3003.0, low=2999.0, close=3002.0,
    )
    monkeypatch.setattr(brain, "_ema", lambda values, period: 3000.0)
    monkeypatch.setattr(brain, "_rsi", lambda values: 60.0)
    monkeypatch.setattr(brain, "_atr", lambda bars: 1.0)

    first, _ = brain._detect({"D1": d1}, now, 0.0, 0.20)
    assert any(item["strategy_id"] == "S14" for item in first)

    d1.append(_bar(
        now,
        open_price=3002.0, high=3005.0, low=3001.0, close=3004.0,
    ))
    continued, _ = brain._detect({"D1": d1}, now + timedelta(days=1), 0.0, 0.20)
    assert not any(item["strategy_id"] == "S14" for item in continued)


def test_s20_detects_handle_rejection_without_ten_day_no_touch_or_extreme_rsi(monkeypatch):
    now = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)
    h1 = [
        _bar(
            now - timedelta(hours=35 - index),
            open_price=3000.0, high=3002.0, low=2998.0, close=3001.0,
        )
        for index in range(34)
    ]
    h1.append(_bar(
        now - timedelta(hours=1),
        open_price=3001.0, high=3006.0, low=2990.0, close=3005.0,
    ))
    monkeypatch.setattr(brain, "_atr", lambda bars, period=14: 10.0)
    monkeypatch.setattr(
        brain, "_rsi",
        lambda values, n=14: 49.0 if len(values) == 34 else 50.0,
    )

    result = brain.scan_strategy_brain(
        {"H1": h1}, now=now, spread_price=0.10, max_scalp_spread_price=0.20
    )
    candidate = next(item for item in result["candidates"] if item["strategy_id"] == "S20")
    assert candidate["direction"] == "buy"
    assert candidate["trigger_level"] == 3000.0
    assert "RSI was recovering" in candidate["rationale"]
    assert result["strategy_evaluations"]["S20"]["data_ready"] is True
    assert result["strategy_evaluations"]["S20"]["missing_data"] == {}


def test_s20_first_touch_event_is_deduplicated_for_the_daily_session(monkeypatch):
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    h1 = [
        _bar(now - timedelta(hours=35 - index))
        for index in range(35)
    ]
    d1 = [
        _bar(now - timedelta(days=12 - index))
        for index in range(12)
    ]
    detail = {
        "coverage": {},
        "regime": {"label": "normal_realized_volatility", "risk_multiplier": 1.0},
        "notes": [],
    }
    calls = {"count": 0}

    def detect(bars, current, spread, max_spread, **kwargs):
        calls["count"] += 1
        direction = "buy" if calls["count"] == 1 else "sell"
        return ([{
            "strategy_id": "S20",
            "strategy": "First-touch round-number rejection",
            "direction": direction,
            "timeframe": "H1",
            "state": "TRIGGERED",
            "source_bar_at": bars["H1"][-1]["time"].isoformat(),
            "reference_entry": 3000.0,
            "reference_stop": 2990.0 if direction == "buy" else 3010.0,
            "reference_target": 3025.0 if direction == "buy" else 2975.0,
            "reference_risk_reward": 2.5,
            "trigger_level": 3000.0,
            "rationale": "First-touch test.",
            "invalidation": "Beyond structural stop.",
            "data_source": "MT5 broker XAUUSD completed OHLC",
            "is_order": False,
        }], detail)

    monkeypatch.setattr(brain, "_detect", detect)
    first = brain.scan_strategy_brain({"H1": h1, "D1": d1}, now=now)
    next_h1 = _bar(now, open_price=3000.0, high=3002.0, low=2998.0, close=3001.0)
    second = brain.scan_strategy_brain(
        {"H1": h1 + [next_h1], "D1": d1},
        previous_state=first,
        now=now + timedelta(hours=1),
    )

    first_candidate = next(x for x in first["candidates"] if x["strategy_id"] == "S20")
    second_candidate = next(x for x in second["candidates"] if x["strategy_id"] == "S20")
    assert first_candidate["event_key"] == second_candidate["event_key"]
    assert not any(
        item["strategy_id"] == "S20"
        and item["transition"].endswith("->TRIGGERED")
        for item in second["transitions"]
    )


    
def test_s12_squeeze_only_triggers_on_first_close_through_range(monkeypatch):
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    h1 = [
        _bar(
            now - timedelta(hours=45 - index),
            open_price=3000.0, high=3001.0, low=2999.0,
            close=3000.0, volume=100.0,
        )
        for index in range(45)
    ]
    h1[-1] = _bar(
        h1[-1].timestamp,
        open_price=3001.0, high=3003.0, low=3000.0,
        close=3002.0, volume=200.0,
    )
    monkeypatch.setattr(brain, "_atr", lambda bars: 1.0)

    first, _ = brain._detect({"H1": h1}, now, 0.0, 0.20)
    assert any(item["strategy_id"] == "S12" for item in first)

    h1.append(_bar(
        now,
        open_price=3003.0, high=3005.0, low=3002.0,
        close=3004.0, volume=200.0,
    ))
    continuation, _ = brain._detect(
        {"H1": h1}, now + timedelta(hours=1), 0.0, 0.20
    )
    assert not any(item["strategy_id"] == "S12" for item in continuation)


def test_s21_donchian_breakout_does_not_retrigger_each_higher_daily_close(monkeypatch):
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    d1 = [
        _bar(
            now - timedelta(days=60 - index),
            open_price=3000.0, high=3001.0, low=2999.0, close=3000.0,
        )
        for index in range(60)
    ]
    d1[-1] = _bar(
        d1[-1].timestamp,
        open_price=3000.0, high=3003.0, low=2999.0, close=3002.0,
    )
    monkeypatch.setattr(brain, "_atr", lambda bars: 1.0)

    first, _ = brain._detect({"D1": d1}, now, 0.0, 0.20)
    assert any(item["strategy_id"] == "S21" for item in first)

    d1.append(_bar(
        now,
        open_price=3002.0, high=3005.0, low=3001.0, close=3004.0,
    ))
    continuation, _ = brain._detect(
        {"D1": d1}, now + timedelta(days=1), 0.0, 0.20
    )
    assert not any(item["strategy_id"] == "S21" for item in continuation)


def test_s10_only_triggers_on_first_expansion_beyond_monday_range(monkeypatch):
    start = datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc)
    d1 = [
        _bar(
            start + timedelta(days=index),
            open_price=3000.0, high=3001.0, low=2999.0, close=3000.0,
        )
        for index in range(8)
    ]
    d1[5] = _bar(
        start + timedelta(days=5),
        open_price=3000.0, high=3005.0, low=2995.0, close=3001.0,
    )
    d1[6] = _bar(
        start + timedelta(days=6),
        open_price=3001.0, high=3008.0, low=3000.0, close=3006.0,
    )
    d1[7] = _bar(
        start + timedelta(days=7),
        open_price=3006.0, high=3010.0, low=3005.0, close=3007.0,
    )
    monkeypatch.setattr(brain, "_atr", lambda bars: 1.0)

    continued, _ = brain._detect(
        {"D1": d1}, start + timedelta(days=8), 0.0, 0.20
    )
    assert not any(item["strategy_id"] == "S10" for item in continued)

    d1[6] = _bar(
        start + timedelta(days=6),
        open_price=3000.0, high=3004.0, low=2999.0, close=3000.0,
    )
    first_expansion, _ = brain._detect(
        {"D1": d1}, start + timedelta(days=8), 0.0, 0.20
    )
    assert any(
        item["strategy_id"] == "S10" and item["direction"] == "buy"
        for item in first_expansion
    )


def test_stable_strategy_event_identity_deduplicates_across_source_bars(monkeypatch):
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    m5 = [
        _bar(now - timedelta(minutes=5 * index))
        for index in range(70, 0, -1)
    ]
    detail = {
        "coverage": {},
        "regime": {"label": "normal_realized_volatility", "risk_multiplier": 1.0},
        "notes": [],
    }

    def detect(bars, current, spread, max_spread, **kwargs):
        return ([{
            "strategy_id": "S06",
            "strategy": "Liquidity sweep + displacement + FVG",
            "direction": "buy",
            "timeframe": "M5",
            "state": "TRIGGERED",
            "source_bar_at": bars["M5"][-1]["time"].isoformat(),
            "event_identity": "sweep-at-11:30|PDL:2980.00",
            "reference_entry": 3000.0,
            "reference_stop": 2990.0,
            "reference_target": 3030.0,
            "reference_risk_reward": 3.0,
            "rationale": "Same sweep event.",
            "invalidation": "Below 2990.",
            "data_source": "MT5 broker XAUUSD completed OHLC",
            "is_order": False,
        }], detail)

    monkeypatch.setattr(brain, "_detect", detect)
    first = brain.scan_strategy_brain({"M5": m5}, now=now)
    next_bar = _bar(now, open_price=3000.0, high=3002.0, low=2999.0, close=3001.0)
    second = brain.scan_strategy_brain(
        {"M5": m5 + [next_bar]},
        previous_state=first,
        now=now + timedelta(minutes=5),
    )

    first_candidate = next(x for x in first["candidates"] if x["strategy_id"] == "S06")
    second_candidate = next(x for x in second["candidates"] if x["strategy_id"] == "S06")
    assert first_candidate["event_key"] == second_candidate["event_key"]
    assert not any(
        item["strategy_id"] == "S06"
        and item["transition"].endswith("->TRIGGERED")
        for item in second["transitions"]
    )


    
def test_s10_uses_mt5_server_weekday_not_utc_weekday(monkeypatch):
    monkeypatch.setattr(brain, "_atr", lambda bars: 1.0)
    # UTC+2 broker daily bars open at 00:00 server time (22:00 UTC).
    # The latest completed candle is Wednesday server time, but its UTC
    # timestamp still falls on Tuesday evening.
    start = datetime(2026, 12, 13, 22, 0, tzinfo=timezone.utc)
    d1 = [
        _bar(
            start + timedelta(days=index),
            open_price=3000.0, high=3001.0, low=2999.0, close=3000.0,
        )
        for index in range(9)
    ]
    # Monday server candle: local Monday 21 December.
    d1[7] = _bar(
        start + timedelta(days=7),
        open_price=3000.0, high=3005.0, low=2995.0, close=3001.0,
    )
    # Tuesday server candle remains inside Monday's range.
    d1[8] = _bar(
        start + timedelta(days=8),
        open_price=3001.0, high=3010.0, low=2999.0, close=3000.0,
    )
    # Move the current completed candle to Wednesday server time while its
    # UTC timestamp is still Tuesday evening.
    d1.append(_bar(
        start + timedelta(days=9),
        open_price=3000.0, high=3008.0, low=2999.0, close=3007.0,
    ))

    utc_result, _ = brain._detect(
        {"D1": d1}, start + timedelta(days=10), 0.0, 0.20,
        server_utc_offset_hours=0.0,
    )
    broker_result, _ = brain._detect(
        {"D1": d1}, start + timedelta(days=10), 0.0, 0.20,
        server_utc_offset_hours=2.0,
    )

    assert not any(item["strategy_id"] == "S10" for item in utc_result)
    assert any(
        item["strategy_id"] == "S10" and item["direction"] == "buy"
        for item in broker_result
    )
