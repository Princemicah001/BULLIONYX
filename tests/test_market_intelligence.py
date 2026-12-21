from datetime import datetime, timezone

from gie.market_intelligence import (
    parse_cftc_gold_rows,
    parse_fred_observations,
    parse_gdelt_articles,
    parse_twelve_data_candles,
)


def test_fred_parser_skips_missing_values_and_preserves_provenance():
    records = parse_fred_observations("DFII10", {
        "observations": [
            {"date": "2026-12-17", "value": "2.86", "realtime_start": "2026-12-18"},
            {"date": "2026-12-18", "value": ".", "realtime_start": "2026-12-19"},
        ]
    })
    assert len(records) == 1
    assert records[0]["provider"] == "fred"
    assert records[0]["series_id"] == "DFII10"
    assert records[0]["value"] == 2.86
    assert records[0]["unit"] == "percent"
    assert records[0]["observed_at"] == datetime(2026, 12, 17, tzinfo=timezone.utc)
    assert records[0]["metadata"]["realtime_start"] == "2026-12-18"


def test_twelve_data_parser_normalizes_ohlc_and_timestamp_to_utc():
    records = parse_twelve_data_candles({
        "meta": {"symbol": "XAU/USD", "interval": "1min", "timezone": "UTC"},
        "values": [{
            "datetime": "2026-12-21 05:30:00",
            "open": "4300.1",
            "high": "4301.5",
            "low": "4299.8",
            "close": "4301.2",
            "volume": "12",
        }]
    })
    assert len(records) == 1
    record = records[0]
    assert record["series_id"] == "XAU/USD:1min"
    assert record["value"] == record["close"] == 4301.2
    assert record["open"] == 4300.1
    assert record["high"] == 4301.5
    assert record["low"] == 4299.8
    assert record["volume"] == 12.0
    assert record["observed_at"].tzinfo == timezone.utc


def test_twelve_data_provider_error_is_not_treated_as_empty_success():
    import pytest

    with pytest.raises(ValueError, match="invalid API key"):
        parse_twelve_data_candles({"status": "error", "message": "invalid API key"})


def test_cftc_parser_calculates_weekly_gold_futures_net_positions():
    records = parse_cftc_gold_rows([
        {
            "report_date_as_yyyy_mm_dd": "2026-12-15T00:00:00.000",
            "contract_market_name": "GOLD - COMMODITY EXCHANGE INC.",
            "cftc_contract_market_code": "088691",
            "open_interest_all": "250000",
            "noncomm_positions_long_all": "180000",
            "noncomm_positions_short_all": "70000",
            "comm_positions_long_all": "50000",
            "comm_positions_short_all": "160000",
            "nonrept_positions_long_all": "20000",
            "nonrept_positions_short_all": "20000",
        },
        {
            "report_date_as_yyyy_mm_dd": "2026-12-15T00:00:00.000",
            "contract_market_name": "SILVER - COMMODITY EXCHANGE INC.",
            "cftc_contract_market_code": "084691",
            "open_interest_all": "100000",
        },
    ])
    by_series = {row["series_id"]: row["value"] for row in records}
    assert by_series["GOLD:088691:open_interest"] == 250000
    assert by_series["GOLD:088691:noncommercial_net"] == 110000
    assert by_series["GOLD:088691:commercial_net"] == -110000
    assert by_series["GOLD:088691:nonreportable_net"] == 0
    assert len(records) == 4


def test_gdelt_parser_stores_article_metadata_not_full_text():
    records = parse_gdelt_articles({
        "articles": [{
            "url": "https://news.example/gold-market",
            "title": "Gold rises as real yields fall",
            "seendate": "20261221T053000Z",
            "domain": "news.example",
            "language": "English",
            "sourcecountry": "US",
            "tone": "-1.25",
        }]
    })
    assert len(records) == 1
    item = records[0]
    assert item["provider"] == "gdelt"
    assert item["title"] == "Gold rises as real yields fall"
    assert item["tone"] == -1.25
    assert item["published_at"].tzinfo == timezone.utc
    assert item["metadata"]["content_policy"] == "metadata_only; article text is not copied"
