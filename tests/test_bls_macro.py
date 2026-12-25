from datetime import datetime, timezone

from gie.market_intelligence import parse_bls_macro


def test_bls_parser_normalizes_macro_series_and_ignores_annual_period():
    payload = {
        "status": "REQUEST_SUCCEEDED",
        "Results": {
            "series": [
                {
                    "seriesID": "CUSR0000SA0",
                    "data": [
                        {"year": "2026", "period": "M10", "periodName": "October", "value": "324.1"},
                        {"year": "2026", "period": "M13", "periodName": "Annual", "value": "323.0"},
                        {"year": "2026", "period": "M11", "periodName": "November", "value": "."},
                    ],
                },
                {
                    "seriesID": "CES0000000001",
                    "data": [
                        {"year": "2026", "period": "M10", "periodName": "October", "value": "159000.5"}
                    ],
                },
            ]
        },
    }

    records = parse_bls_macro(payload)
    by_series = {row["series_id"]: row for row in records}

    assert set(by_series) == {"CUSR0000SA0", "CES0000000001"}
    assert by_series["CUSR0000SA0"]["value"] == 324.1
    assert by_series["CUSR0000SA0"]["observed_at"] == datetime(2026, 10, 1, tzinfo=timezone.utc)
    assert by_series["CUSR0000SA0"]["provider"] == "bls"
    assert by_series["CES0000000001"]["unit"] == "thousands of persons"


def test_bls_parser_rejects_api_error_payload():
    import pytest

    with pytest.raises(ValueError, match="BLS API request failed"):
        parse_bls_macro({"status": "REQUEST_FAILED", "message": ["Invalid registration key"]})
