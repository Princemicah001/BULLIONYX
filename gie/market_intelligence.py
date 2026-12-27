"""Stage 2 market intelligence ingestion.

Pulls macro observations from FRED, XAU/USD candles from Twelve Data, weekly
gold futures positioning from CFTC, and news metadata from GDELT. Provider
payloads are normalized, timestamped, source-attributed and upserted into
separate tables; the Stage 1 research corpus is never modified.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from .config import get_settings
from .db import connect

log = logging.getLogger(__name__)

FRED_BASE = "https://api.stlouisfed.org/fred/series/observations"
BLS_V1_URL = "https://api.bls.gov/publicAPI/v1/timeseries/data/"
BLS_V2_URL = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
CFTC_GOLD_URL = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"
GDELT_DOC_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
TWELVE_DATA_URL = "https://api.twelvedata.com/time_series"

FRED_SERIES: dict[str, dict[str, str]] = {
    "DFII10": {"name": "10-Year Treasury Inflation-Indexed Security (Real Yield)", "unit": "percent", "frequency": "daily"},
    "DGS10": {"name": "10-Year Treasury Constant Maturity Rate", "unit": "percent", "frequency": "daily"},
    "DTWEXBGS": {"name": "Nominal Broad U.S. Dollar Index", "unit": "index", "frequency": "daily"},
    "DFF": {"name": "Effective Federal Funds Rate", "unit": "percent", "frequency": "daily"},
    "CPIAUCSL": {"name": "Consumer Price Index for All Urban Consumers", "unit": "index", "frequency": "monthly"},
    "PCEPI": {"name": "Personal Consumption Expenditures Price Index", "unit": "index", "frequency": "monthly"},
    "UNRATE": {"name": "Unemployment Rate", "unit": "percent", "frequency": "monthly"},
    "PAYEMS": {"name": "All Employees, Total Nonfarm", "unit": "thousands of persons", "frequency": "monthly"},
    "VIXCLS": {"name": "CBOE Volatility Index", "unit": "index", "frequency": "daily"},
    "DCOILWTICO": {"name": "Crude Oil Prices: West Texas Intermediate", "unit": "dollars per barrel", "frequency": "daily"},
}

FRED_SERIES_URL = "https://fred.stlouisfed.org/series/{series_id}"


def _as_utc(value: str | datetime, timezone_name: str = "UTC") -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        parsed = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        if parsed is None:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        try:
            parsed = parsed.replace(tzinfo=ZoneInfo(timezone_name))
        except ZoneInfoNotFoundError:
            parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _number(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text in {".", "NA", "N/A", "null"}:
        return None
    try:
        number = float(text.replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_fred_observations(series_id: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    definition = FRED_SERIES.get(series_id, {})
    records: list[dict[str, Any]] = []
    for item in payload.get("observations") or []:
        value = _number(item.get("value"))
        obs_date = item.get("date")
        if value is None or not obs_date:
            continue
        records.append({
            "provider": "fred",
            "series_id": series_id,
            "observed_at": _as_utc(str(obs_date)),
            "value": value,
            "unit": definition.get("unit"),
            "frequency": definition.get("frequency"),
            "source_url": FRED_SERIES_URL.format(series_id=series_id),
            "metadata": {
                "series_name": definition.get("name"),
                "observation_date": str(obs_date),
                "realtime_start": item.get("realtime_start"),
                "realtime_end": item.get("realtime_end"),
            },
        })
    return records


def parse_twelve_data_candles(payload: dict[str, Any], symbol: str = "XAU/USD") -> list[dict[str, Any]]:
    if str(symbol or "").strip().upper().replace("/", "") != "XAUUSD":
        raise ValueError("BULLIONYX market-price ingestion is restricted to XAU/USD.")
    if payload.get("status") == "error":
        raise ValueError(str(payload.get("message") or "Twelve Data returned an error"))
    meta = payload.get("meta") or {}
    returned_symbol = str(meta.get("symbol") or symbol).strip().upper().replace("/", "")
    if returned_symbol != "XAUUSD":
        raise ValueError("Twelve Data response metadata is not for XAU/USD.")
    tz_name = str(meta.get("timezone") or "UTC")
    interval = str(meta.get("interval") or "1min")
    records: list[dict[str, Any]] = []
    for candle in payload.get("values") or []:
        stamp = candle.get("datetime")
        open_price = _number(candle.get("open"))
        high_price = _number(candle.get("high"))
        low_price = _number(candle.get("low"))
        close = _number(candle.get("close"))
        if not stamp or None in (open_price, high_price, low_price, close):
            continue
        if (
            min(open_price, high_price, low_price, close) <= 0
            or high_price < max(open_price, close, low_price)
            or low_price > min(open_price, close, high_price)
        ):
            continue
        records.append({
            "provider": "twelve_data",
            "series_id": f"{symbol}:{interval}",
            "observed_at": _as_utc(str(stamp), tz_name),
            "value": close,
            "open": open_price,
            "high": high_price,
            "low": low_price,
            "close": close,
            "volume": _number(candle.get("volume")),
            "unit": "USD per troy ounce",
            "frequency": interval,
            "source_url": "https://twelvedata.com/commodities",
            "metadata": {
                "symbol": symbol,
                "instrument_name": meta.get("name"),
                "exchange": meta.get("exchange"),
                "timezone": tz_name,
                "provider_timezone_assumption": "UTC" if not meta.get("timezone") else None,
            },
        })
    return records


def parse_cftc_gold_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize CFTC Legacy Futures Only positioning; weekly futures proxy, not spot."""
    fields = {
        "open_interest": ("open_interest_all",),
        "noncommercial_long": ("noncomm_positions_long_all", "noncommercial_positions_long_all"),
        "noncommercial_short": ("noncomm_positions_short_all", "noncommercial_positions_short_all"),
        "commercial_long": ("comm_positions_long_all", "commercial_positions_long_all"),
        "commercial_short": ("comm_positions_short_all", "commercial_positions_short_all"),
        "nonreportable_long": ("nonrept_positions_long_all", "nonreportable_positions_long_all"),
        "nonreportable_short": ("nonrept_positions_short_all", "nonreportable_positions_short_all"),
    }
    records: list[dict[str, Any]] = []
    for row in rows:
        market = str(row.get("contract_market_name") or row.get("market_and_exchange_names") or "")
        if "gold" not in market.lower():
            continue
        report_date = row.get("report_date_as_yyyy_mm_dd") or row.get("report_date")
        if not report_date:
            continue
        stamp = _as_utc(str(report_date))
        market_code = str(row.get("cftc_contract_market_code") or row.get("cftc_market_code") or "")
        market_key = market_code or "".join(ch.lower() if ch.isalnum() else "_" for ch in market)
        parsed: dict[str, float | None] = {}
        for label, aliases in fields.items():
            raw = next((row.get(alias) for alias in aliases if row.get(alias) is not None), None)
            parsed[label] = _number(raw)
        net_fields = {
            "noncommercial_net": ("noncommercial_long", "noncommercial_short"),
            "commercial_net": ("commercial_long", "commercial_short"),
            "nonreportable_net": ("nonreportable_long", "nonreportable_short"),
        }
        for metric, (long_key, short_key) in net_fields.items():
            long_value, short_value = parsed[long_key], parsed[short_key]
            parsed[metric] = long_value - short_value if long_value is not None and short_value is not None else None
        for metric in ("open_interest", "noncommercial_net", "commercial_net", "nonreportable_net"):
            value = parsed.get(metric)
            if value is None:
                continue
            records.append({
                "provider": "cftc",
                "series_id": f"GOLD:{market_key}:{metric}",
                "observed_at": stamp,
                "value": value,
                "unit": "contracts",
                "frequency": "weekly",
                "source_url": "https://publicreporting.cftc.gov/Commitments-of-Traders/Legacy-Futures-Only/6dca-aqww",
                "metadata": {
                    "contract_market_name": market,
                    "report_date": stamp.date().isoformat(),
                    "report_type": "Legacy Futures Only",
                    "interpretation": "Weekly gold futures positioning; not a spot-market position measure.",
                },
            })
    return records


def parse_gdelt_articles(payload: dict[str, Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for article in payload.get("articles") or []:
        url = str(article.get("url") or "").strip()
        title = str(article.get("title") or "").strip()
        if not url.startswith("https://") or not title:
            continue
        seen = str(article.get("seendate") or "")
        try:
            published_at = _as_utc(seen)
        except (ValueError, TypeError):
            published_at = None
        if published_at is None:
            continue
        records.append({
            "provider": "gdelt",
            "external_id": url,
            "url": url,
            "title": title[:1000],
            "published_at": published_at,
            "source_domain": str(article.get("domain") or ""),
            "language": str(article.get("language") or ""),
            "tone": _number(article.get("tone")),
            "metadata": {
                "source_country": article.get("sourcecountry"),
                "social_image": article.get("socialimage"),
                "source_collection": article.get("sourceCollection"),
                "content_policy": "metadata_only; article text is not copied",
            },
        })
    return records


def _upsert_observations(records: list[dict[str, Any]]) -> int:
    if not records:
        return 0
    values = [
        (
            item["provider"], item["series_id"], item["observed_at"], item.get("value"),
            item.get("open"), item.get("high"), item.get("low"), item.get("close"),
            item.get("volume"), item.get("unit"), item.get("frequency"),
            item["source_url"], json.dumps(item.get("metadata") or {}, ensure_ascii=False),
        )
        for item in records
    ]
    with connect() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO market_observations(
                       provider, series_id, observed_at, value, open, high, low, close,
                       volume, unit, frequency, source_url, metadata
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                   ON CONFLICT(provider, series_id, observed_at) DO UPDATE SET
                       value=EXCLUDED.value, open=EXCLUDED.open, high=EXCLUDED.high,
                       low=EXCLUDED.low, close=EXCLUDED.close, volume=EXCLUDED.volume,
                       unit=EXCLUDED.unit, frequency=EXCLUDED.frequency,
                       source_url=EXCLUDED.source_url, metadata=EXCLUDED.metadata,
                       retrieved_at=NOW()""",
                values,
            )
            return max(0, int(cur.rowcount))


def _upsert_news(records: list[dict[str, Any]]) -> int:
    if not records:
        return 0
    values = [
        (
            item["provider"], item["external_id"], item["url"], item["title"],
            item["published_at"], item.get("source_domain"), item.get("language"),
            item.get("tone"), json.dumps(item.get("metadata") or {}, ensure_ascii=False),
        )
        for item in records
    ]
    with connect() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO market_news(
                       provider, external_id, url, title, published_at, source_domain,
                       language, tone, metadata
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                   ON CONFLICT(provider, url) DO UPDATE SET
                       external_id=EXCLUDED.external_id, title=EXCLUDED.title,
                       published_at=EXCLUDED.published_at,
                       source_domain=EXCLUDED.source_domain, language=EXCLUDED.language,
                       tone=EXCLUDED.tone, metadata=EXCLUDED.metadata,
                       retrieved_at=NOW()""",
                values,
            )
            return max(0, int(cur.rowcount))


async def sync_fred(start_date: str) -> dict[str, Any]:
    settings = get_settings()
    if not settings.fred_api_key:
        return {"status": "skipped", "reason": "FRED_API_KEY is not configured", "observations": 0}
    total = 0
    series_results: dict[str, Any] = {}
    async with httpx.AsyncClient(timeout=httpx.Timeout(settings.request_timeout_seconds)) as client:
        for series_id in FRED_SERIES:
            try:
                response = await client.get(FRED_BASE, params={
                    "series_id": series_id,
                    "api_key": settings.fred_api_key,
                    "file_type": "json",
                    "observation_start": start_date,
                    "sort_order": "asc",
                    "limit": 100000,
                })
                response.raise_for_status()
                payload = response.json()
                records = parse_fred_observations(series_id, payload)
                stored = _upsert_observations(records)
                total += stored
                series_results[series_id] = {"status": "ok", "observations": len(records), "stored": stored}
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                log.warning("FRED series %s failed: %s", series_id, exc)
                series_results[series_id] = {"status": "error", "error": str(exc)[:500]}
    return {
        "status": "ok" if any(x["status"] == "ok" for x in series_results.values()) else "error",
        "observations_stored": total,
        "series": series_results,
    }


BLS_SERIES: dict[str, dict[str, str]] = {
    "CUSR0000SA0": {"name":"CPI-U all items, seasonally adjusted","unit":"index","frequency":"monthly"},
    "WPUFD4": {"name":"PPI final demand, not seasonally adjusted","unit":"index","frequency":"monthly"},
    "CES0000000001": {"name":"All employees, total nonfarm","unit":"thousands of persons","frequency":"monthly"},
    "LNS14000000": {"name":"Unemployment rate","unit":"percent","frequency":"monthly"},
    "JTS100000000000000JOL": {"name":"JOLTS total nonfarm job openings","unit":"thousands of jobs","frequency":"monthly"},
}


def parse_bls_macro(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse official BLS API series observations into market-observation records."""
    results = payload.get("Results") or {}
    if payload.get("status") not in (None, "REQUEST_SUCCEEDED"):
        messages = payload.get("message") or []
        raise ValueError("BLS API request failed: " + "; ".join(str(x) for x in messages)[:400])
    records: list[dict[str, Any]] = []
    for series in results.get("series") or []:
        series_id = str(series.get("seriesID") or "")
        definition = BLS_SERIES.get(series_id)
        if not definition:
            continue
        for item in series.get("data") or []:
            period = str(item.get("period") or "")
            if not period.startswith("M") or period in {"M13"}:
                continue
            value = _number(item.get("value"))
            try:
                year, month = int(item["year"]), int(period[1:])
                observed_at = datetime(year, month, 1, tzinfo=timezone.utc)
            except (KeyError, TypeError, ValueError):
                continue
            if value is None or not 1 <= month <= 12:
                continue
            records.append({
                "provider": "bls",
                "series_id": series_id,
                "observed_at": observed_at,
                "value": value,
                "unit": definition["unit"],
                "frequency": definition["frequency"],
                "source_url": f"https://www.bls.gov/data/",
                "metadata": {
                    "series_name": definition["name"],
                    "period": period,
                    "period_name": item.get("periodName"),
                    "year": year,
                    "latest": item.get("latest") == "true",
                    "footnotes": item.get("footnotes") or [],
                    "release_vintage": "current_api_response; original first-print values must be archived at release time",
                },
            })
    return records


async def sync_bls_macro() -> dict[str, Any]:
    """Fetch core monthly US inflation/labour series from the free BLS public API.

    Without BLS_API_KEY this uses the lower-quota, unregistered v1 endpoint.
    With a free BLS registration key it uses v2 and its higher public limits.
    This is scheduled at a slow cadence, never polled in the tick/entry loop.
    """
    settings = get_settings()
    today = datetime.now(timezone.utc)
    body: dict[str, Any] = {
        "seriesid": list(BLS_SERIES),
        "startyear": str(today.year - 2),
        "endyear": str(today.year),
    }
    if settings.bls_api_key:
        url = BLS_V2_URL
        body["registrationkey"] = settings.bls_api_key
        api_version = "v2_registered_free_key"
    else:
        url = BLS_V1_URL
        api_version = "v1_unregistered_public_quota"
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(settings.request_timeout_seconds),
        headers={"User-Agent": settings.user_agent},
    ) as client:
        response = await client.post(url, json=body)
        response.raise_for_status()
        payload = response.json()
    records = parse_bls_macro(payload)
    stored = _upsert_observations(records)
    return {
        "status": "ok" if records else "empty",
        "api_version": api_version,
        "series_requested": len(BLS_SERIES),
        "observations_received": len(records),
        "observations_stored": stored,
        "source_url": "https://www.bls.gov/developers/",
        "subscription_cost": 0,
        "source_note": "Official BLS observations; latest values can be revised. RSS release headlines provide discovery, while this API provides current series data. No subscription.",
    }


async def sync_twelve_data(symbol: str = "XAU/USD", interval: str = "1min", outputsize: int = 500) -> dict[str, Any]:
    if str(symbol or "").strip().upper().replace("/", "") != "XAUUSD":
        raise ValueError("BULLIONYX market-price sync is restricted to XAU/USD.")
    settings = get_settings()
    if not settings.twelve_data_api_key:
        return {"status": "skipped", "reason": "TWELVE_DATA_API_KEY is not configured", "candles": 0}
    async with httpx.AsyncClient(timeout=httpx.Timeout(settings.request_timeout_seconds)) as client:
        response = await client.get(TWELVE_DATA_URL, params={
            "symbol": symbol,
            "interval": interval,
            "outputsize": max(1, min(int(outputsize), 5000)),
            "timezone": "UTC",
            "apikey": settings.twelve_data_api_key,
        })
        response.raise_for_status()
        payload = response.json()
    records = parse_twelve_data_candles(payload, symbol=symbol)
    stored = _upsert_observations(records)
    return {
        "status": "ok",
        "symbol": symbol,
        "interval": interval,
        "candles_received": len(records),
        "candles_stored": stored,
        "provider_note": "Third-party commodity aggregate; validate against broker XAUUSD quotes before strategy/backtest use.",
    }


async def sync_cftc_gold() -> dict[str, Any]:
    settings = get_settings()
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(settings.request_timeout_seconds),
        headers={"User-Agent": settings.user_agent},
    ) as client:
        response = await client.get(CFTC_GOLD_URL, params={
            "$where": "contract_market_name like '%GOLD%'",
            "$order": "report_date_as_yyyy_mm_dd DESC",
            "$limit": "100",
        })
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, list):
        raise ValueError("Unexpected CFTC response: expected a JSON array")
    records = parse_cftc_gold_rows(payload)
    stored = _upsert_observations(records)
    return {
        "status": "ok",
        "rows_received": len(payload),
        "observations_received": len(records),
        "observations_stored": stored,
        "source_note": "CFTC Legacy Futures Only weekly gold futures positioning; not spot XAUUSD positioning.",
    }


async def sync_gdelt_news() -> dict[str, Any]:
    settings = get_settings()
    query = '("gold" OR "XAU/USD" OR "Federal Reserve" OR "real yields" OR "Treasury yields" OR "US dollar" OR inflation OR "central bank gold")'
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(settings.request_timeout_seconds),
        headers={"User-Agent": settings.user_agent},
    ) as client:
        try:
            response = await client.get(GDELT_DOC_URL, params={
                "query": query,
                "mode": "ArtList",
                "format": "json",
                "maxrecords": 80,
                "timespan": "7d",
                "sort": "DateDesc",
            })
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            retry_after = exc.response.headers.get("Retry-After")
            log.warning("GDELT discovery feed unavailable (HTTP %s); retaining existing official RSS cache.", status_code)
            return {
                "status": "degraded",
                "provider": "gdelt_discovery",
                "http_status": status_code,
                "retry_after": retry_after,
                "articles_received": 0,
                "articles_stored": 0,
                "source_note": "Optional GDELT discovery source unavailable; official primary-source RSS remains authoritative.",
            }
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            log.warning("GDELT discovery request failed: %s", exc)
            return {
                "status": "degraded",
                "provider": "gdelt_discovery",
                "error": f"{type(exc).__name__}: {exc}"[:400],
                "articles_received": 0,
                "articles_stored": 0,
                "source_note": "Optional GDELT discovery source unavailable; official primary-source RSS remains authoritative.",
            }
        try:
            payload = response.json()
        except ValueError:
            content_type = response.headers.get("content-type", "")
            body_preview = " ".join((response.text or "")[:160].split())
            log.warning(
                "GDELT returned a non-JSON response (content-type=%s, body=%r)",
                content_type,
                body_preview,
            )
            return {
                "status": "degraded",
                "articles_received": 0,
                "articles_stored": 0,
                "window": "7d",
                "source_note": "GDELT returned a non-JSON response; no articles were ingested.",
            }
    if not isinstance(payload, dict):
        log.warning("GDELT returned an unexpected JSON type: %s", type(payload).__name__)
        return {
            "status": "degraded",
            "articles_received": 0,
            "articles_stored": 0,
            "window": "7d",
            "source_note": "GDELT returned an unexpected JSON type; no articles were ingested.",
        }
    records = parse_gdelt_articles(payload)
    stored = _upsert_news(records)
    return {
        "status": "ok",
        "articles_received": len(payload.get("articles") or []),
        "articles_stored": stored,
        "window": "7d",
        "source_note": "Article metadata and links only; GDELT relevance/tone are noisy discovery signals, not verified market impact.",
    }


async def run_market_sync(
    start_date: str = "2000-01-01",
    include_news: bool = True,
    include_cot: bool = True,
    include_price: bool = False,
) -> dict[str, Any]:
    """Run the configured Stage 2 sources; partial provider failures do not erase data."""
    date.fromisoformat(start_date)
    results: dict[str, Any] = {}
    for name, task in (
        ("fred", sync_fred(start_date)),
        ("bls", sync_bls_macro()),
        ("twelve_data", sync_twelve_data() if include_price else asyncio.sleep(0, result={"status": "skipped", "reason": "disabled"})),
        ("cftc", sync_cftc_gold() if include_cot else asyncio.sleep(0, result={"status": "skipped", "reason": "disabled"})),
        ("gdelt", sync_gdelt_news() if include_news else asyncio.sleep(0, result={"status": "skipped", "reason": "disabled"})),
    ):
        try:
            results[name] = await task
        except Exception as exc:
            log.exception("Market-data provider %s failed", name)
            results[name] = {"status": "error", "error": str(exc)[:1000]}
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "start_date": start_date,
        "providers": results,
        "database_tables": ["market_observations", "market_news"],
        "stage1_corpus_modified": False,
        "data_quality_rules": [
            "Every observation retains provider, series, timestamp, unit/frequency and source URL.",
            "Missing provider keys are reported as skipped, not silently substituted.",
            "FRED release dates and frequencies differ; latest does not mean real-time.",
            "CFTC gold positioning is a weekly futures-only proxy, not spot positioning.",
            "Twelve Data is optional and disabled by default; broker MT5 XAUUSD remains the execution-price source.",
            "GDELT article metadata is discovery context, not proof of causality or sentiment impact.",
        ],
    }


def market_status() -> dict[str, Any]:
    with connect() as conn:
        observations = conn.execute(
            """SELECT provider, COUNT(*) AS records, COUNT(DISTINCT series_id) AS series,
                      MAX(observed_at) AS latest_observation, MAX(retrieved_at) AS last_retrieved
                 FROM market_observations GROUP BY provider ORDER BY provider"""
        ).fetchall()
        news = conn.execute(
            """SELECT provider, COUNT(*) AS records, MAX(published_at) AS latest_published,
                      MAX(retrieved_at) AS last_retrieved
                 FROM market_news GROUP BY provider ORDER BY provider"""
        ).fetchall()
    return {
        "observations": [dict(row) for row in observations],
        "news": [dict(row) for row in news],
    }
