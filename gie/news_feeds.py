"""Low-cost, resilient ingestion of authoritative US macro-news RSS feeds.

RSS headlines are primary-source discovery metadata. They are never treated as
a substitute for opening and verifying the linked release before using facts.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import random
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse
from typing import Any

import feedparser
import httpx

from .config import get_settings

log = logging.getLogger(__name__)

OFFICIAL_FEEDS: dict[str, dict[str, str]] = {
    "fed_all_press": {
        "url": "https://www.federalreserve.gov/feeds/press_all.xml",
        "domain": "www.federalreserve.gov",
        "publisher": "Federal Reserve Board — all press releases",
    },
    "fed_monetary": {
        "url": "https://www.federalreserve.gov/feeds/press_monetary.xml",
        "domain": "www.federalreserve.gov",
        "publisher": "Federal Reserve Board — monetary policy",
    },
    "bls_cpi": {
        "url": "https://www.bls.gov/feed/cpi.rss",
        "domain": "www.bls.gov",
        "publisher": "U.S. Bureau of Labor Statistics — CPI",
    },
    "bls_employment": {
        "url": "https://www.bls.gov/feed/empsit.rss",
        "domain": "www.bls.gov",
        "publisher": "U.S. Bureau of Labor Statistics — Employment Situation",
    },
    "bls_ppi": {
        "url": "https://www.bls.gov/feed/ppi.rss",
        "domain": "www.bls.gov",
        "publisher": "U.S. Bureau of Labor Statistics — PPI",
    },
    "bls_jolts": {
        "url": "https://www.bls.gov/feed/jolts.rss",
        "domain": "www.bls.gov",
        "publisher": "U.S. Bureau of Labor Statistics — JOLTS",
    },
    "bea_releases": {
        "url": "https://apps.bea.gov/rss/rss.xml",
        "domain": "apps.bea.gov",
        "publisher": "U.S. Bureau of Economic Analysis",
    },
    "ecb_mid": {
        "url": "https://mid.ecb.europa.eu/rss/mid.xml",
        "domain": "mid.ecb.europa.eu",
        "publisher": "European Central Bank — Market Information Dissemination",
    },
    "boj_whats_new": {
        "url": "https://www.boj.or.jp/en/rss/whatsnew.xml",
        "domain": "www.boj.or.jp",
        "publisher": "Bank of Japan",
    },
    "boe_publications": {
        "url": "https://www.bankofengland.co.uk/rss/publications",
        "domain": "www.bankofengland.co.uk",
        "publisher": "Bank of England — publications",
    },
}
MAX_AGE = timedelta(days=45)  # monthly macro releases remain useful as reference data
MAX_FUTURE_SKEW = timedelta(minutes=10)
MAX_ENTRIES_PER_FEED = 40
_RETRYABLE = {408, 425, 429, 500, 502, 503, 504}


def _entry_datetime(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        value = entry.get(key)
        if value:
            try:
                return datetime(*value[:6], tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
    for key in ("published", "updated", "created"):
        value = entry.get(key)
        if value:
            try:
                parsed = parsedate_to_datetime(str(value))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed.astimezone(timezone.utc)
            except (TypeError, ValueError, OverflowError):
                continue
    return None


def parse_official_feed(
    feed_bytes: bytes,
    source_id: str,
    source: dict[str, str],
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Parse one allowlisted feed, rejecting malformed, stale and future entries."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    parsed = feedparser.parse(feed_bytes)
    if getattr(parsed, "bozo", False) and not parsed.entries:
        raise ValueError(f"Malformed RSS/Atom feed: {getattr(parsed, 'bozo_exception', 'unknown error')}")
    records: list[dict[str, Any]] = []
    for entry in parsed.entries[:MAX_ENTRIES_PER_FEED]:
        title = " ".join(str(entry.get("title") or "").split()).strip()
        link = str(entry.get("link") or "").strip()
        stamp = _entry_datetime(entry)
        host = (urlparse(link).hostname or "").lower()
        allowed = source["domain"].lower()
        if not title or not link.startswith("https://") or host != allowed:
            continue
        if stamp is None or stamp > now + MAX_FUTURE_SKEW or stamp < now - MAX_AGE:
            continue
        summary = " ".join(str(entry.get("summary") or "").split()).strip()
        identity = str(entry.get("id") or link)
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        records.append({
            "provider": f"rss:{source_id}",
            "external_id": digest,
            "url": link,
            "title": title[:1000],
            "published_at": stamp,
            "source_domain": host,
            "language": "en",
            "tone": None,
            "metadata": {
                "publisher": source["publisher"],
                "summary": summary[:1200],
                "source_tier": "official_primary",
                "feed_id": source_id,
                "date_validation": "published_at_within_10m_future_skew_and_45d_macro_reference_window",
            },
        })
    return records


async def _get_feed(client: httpx.AsyncClient, url: str, attempts: int = 3) -> bytes:
    last_error: Exception | None = None
    attempts = max(1, min(int(attempts), 3))
    for attempt in range(attempts):
        try:
            response = await client.get(url)
            if response.status_code in _RETRYABLE:
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = min(30.0, max(1.0, float(retry_after))) if retry_after else min(20.0, 2 ** attempt + random.random())
                except ValueError:
                    delay = min(20.0, 2 ** attempt + random.random())
                if attempt < attempts - 1:
                    await asyncio.sleep(delay)
                    continue
            response.raise_for_status()
            if not response.content:
                raise ValueError("Feed returned an empty response")
            return response.content
        except (httpx.HTTPError, ValueError) as exc:
            last_error = exc
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status not in _RETRYABLE and not isinstance(exc, httpx.TransportError):
                break
            if attempt < attempts - 1:
                await asyncio.sleep(min(20.0, 2 ** attempt + random.random()))
    raise RuntimeError(f"Feed fetch failed after bounded retries: {type(last_error).__name__}: {last_error}") from last_error


async def sync_official_news() -> dict[str, Any]:
    """Fetch feeds independently; one provider outage never discards other sources."""
    from .market_intelligence import _upsert_news

    settings = get_settings()
    timeout = httpx.Timeout(connect=6.0, read=8.0, write=6.0, pool=4.0)
    headers = {
        "User-Agent": settings.user_agent or "BULLIONYX/1.0 (+official macro RSS reader)",
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.5",
    }
    semaphore = asyncio.Semaphore(3)

    async def fetch_one(source_id: str, source: dict[str, str], client: httpx.AsyncClient):
        async with semaphore:
            try:
                payload = await _get_feed(client, source["url"], attempts=2 if source_id == "bea_releases" else 3)
                records = parse_official_feed(payload, source_id, source)
                return source_id, records, None
            except Exception as exc:
                log.warning("Official news feed %s failed: %s", source_id, exc)
                return source_id, [], f"{type(exc).__name__}: {exc}"[:400]

    async with httpx.AsyncClient(timeout=timeout, headers=headers, follow_redirects=True) as client:
        results = await asyncio.gather(*[
            fetch_one(source_id, source, client)
            for source_id, source in OFFICIAL_FEEDS.items()
        ])

    all_records: list[dict[str, Any]] = []
    sources: dict[str, Any] = {}
    for source_id, records, error in results:
        all_records.extend(records)
        sources[source_id] = {
            "status": "error" if error else ("ok" if records else "empty"),
            "received": len(records),
            "error": error,
        }
    stored = await asyncio.to_thread(_upsert_news, all_records) if all_records else 0
    successful_sources = sum(1 for item in sources.values() if item["status"] != "error")
    if successful_sources == len(sources):
        status = "ok" if all_records else "empty"
    elif successful_sources or all_records:
        status = "degraded"
    else:
        status = "unavailable"
    return {
        "status": status,
        "provider": "official_primary_rss",
        "sources": sources,
        "failed_sources": [key for key, value in sources.items() if value["status"] == "error"],
        "articles_received": len(all_records),
        "articles_stored": stored,
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "source_note": "Free official Fed, BLS, BEA, ECB, BoJ and BoE RSS metadata retained for up to 45 days as macro reference. Feed headlines are discovery metadata, not real-time consensus or a verified trade trigger. Open the linked primary release before using factual claims; article text is not republished.",
    }
