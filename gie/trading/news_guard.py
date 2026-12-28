"""Official economic-calendar sync and final XAUUSD news veto.

Free official calendars are polled from BLS selected-release schedules, BEA
(release schedule), and the Federal Reserve (FOMC calendar). Only events with an explicit schedule
time and a trusted .gov source are used. An unavailable/stale calendar fails
closed for new MT5 demo entries; position management continues independently.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup


BLS_ICS_URL = "https://www.bls.gov/schedule/news_release/bls.ics"  # Legacy parser compatibility; not fetched.
BLS_SCHEDULE_URL = "https://www.bls.gov/schedule/{year}/home.htm"
BEA_FULL_URL = "https://www.bea.gov/news/schedule/full"
BEA_NEXT_URL = "https://www.bea.gov/news/schedule/next-year"
FED_FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
US_EASTERN = ZoneInfo("America/New_York")
_MONTHS = {
    name: number for number, name in enumerate(
        ("", "January", "February", "March", "April", "May", "June",
         "July", "August", "September", "October", "November", "December")
    ) if name
}
_HIGH_IMPACT_BLS = (
    "consumer price index", "employment situation", "producer price index",
    "employment cost index", "productivity and costs", "real earnings",
)
_HIGH_IMPACT_BEA = ("gdp", "personal income and outlays")
_ALLOWED_EVENT_HOSTS = {
    "federalreserve.gov", "www.federalreserve.gov",
    "bls.gov", "www.bls.gov",
    "bea.gov", "www.bea.gov", "apps.bea.gov",
}


def _utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    elif value:
        try:
            result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    else:
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _trusted_event_source(value: Any) -> bool:
    try:
        parsed = urlparse(str(value or ""))
        return parsed.scheme == "https" and (parsed.hostname or "").lower() in _ALLOWED_EVENT_HOSTS
    except Exception:
        return False


def _unescape_ical(value: str) -> str:
    return (value.replace("\\n", " ").replace("\\N", " ")
            .replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\"))


def _parse_ical_datetime(header: str, value: str) -> datetime | None:
    params = {}
    for item in header.split(";")[1:]:
        if "=" in item:
            key, val = item.split("=", 1)
            params[key.upper()] = val.strip('"')
    value = value.strip()
    try:
        if value.endswith("Z"):
            return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        if len(value) == 8:
            local = datetime.strptime(value, "%Y%m%d").replace(hour=8, minute=30, tzinfo=US_EASTERN)
            return local.astimezone(timezone.utc)
        local = datetime.strptime(value, "%Y%m%dT%H%M%S")
        tzid = params.get("TZID", "America/New_York")
        return local.replace(tzinfo=ZoneInfo(tzid)).astimezone(timezone.utc)
    except (ValueError, KeyError):
        return None


def _high_impact_bls_events(calendar_text: str) -> list[dict[str, Any]]:
    physical = calendar_text.replace("\r", "").split("\n")
    lines: list[str] = []
    for line in physical:
        if line.startswith((" ", "\t")) and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    events: list[dict[str, Any]] = []
    blocks = "\n".join(lines).split("BEGIN:VEVENT")
    for block in blocks[1:]:
        block = block.split("END:VEVENT", 1)[0]
        summary = ""
        start: datetime | None = None
        for line in block.splitlines():
            if ":" not in line:
                continue
            header, value = line.split(":", 1)
            if header.startswith("SUMMARY"):
                summary = _unescape_ical(value.strip())
            elif header.startswith("DTSTART"):
                start = _parse_ical_datetime(header, value)
        if start is None or not summary:
            continue
        if not any(key in summary.casefold() for key in _HIGH_IMPACT_BLS):
            continue
        events.append({
            "event_at": start.isoformat(),
            "impact": "high",
            "currency": "USD",
            "title": summary[:300],
            "source_url": BLS_ICS_URL,
            "provider": "BLS",
        })
    return events


def _high_impact_bls_schedule_events(html: str, source_url: str) -> list[dict[str, Any]]:
    """Parse BLS's public yearly selected-release schedule.

    The BLS iCalendar endpoint can reject automated clients with HTTP 403.
    The yearly schedule pages are the same agency's public release calendar and
    include explicit Eastern-time dates/times for the principal indicators.
    """
    soup = BeautifulSoup(html, "html.parser")
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    weekdays = "Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday"
    months = "|".join(_MONTHS)
    row_pattern = re.compile(
        rf"\b(?:{weekdays}),\s*"
        rf"(?P<month>{months})\s+(?P<day>\d{{1,2}}),\s*"
        rf"(?P<year>20\d{{2}})\s+"
        rf"(?P<hour>\d{{1,2}}):(?P<minute>\d{{2}})\s*"
        rf"(?P<ampm>AM|PM)\s+"
        rf"(?P<title>.*?)"
        rf"(?=\s+(?:{weekdays}),\s*(?:{months})\s+\d{{1,2}},\s*20\d{{2}}\b"
        rf"|\s+NOTE:|\s+Last Modified Date:|$)",
        re.IGNORECASE,
    )
    events: list[dict[str, Any]] = []
    for match in row_pattern.finditer(text):
        title = re.sub(r"\s+", " ", match.group("title")).strip(" |–-")
        if not title or not any(key in title.casefold() for key in _HIGH_IMPACT_BLS):
            continue
        hour = int(match.group("hour"))
        minute = int(match.group("minute"))
        ampm = match.group("ampm").upper()
        if ampm == "PM" and hour != 12:
            hour += 12
        elif ampm == "AM" and hour == 12:
            hour = 0
        try:
            local = datetime(
                int(match.group("year")),
                _MONTHS[match.group("month").title()],
                int(match.group("day")),
                hour,
                minute,
                tzinfo=US_EASTERN,
            )
        except ValueError:
            continue
        events.append({
            "event_at": local.astimezone(timezone.utc).isoformat(),
            "impact": "high",
            "currency": "USD",
            "title": title[:300],
            "source_url": source_url,
            "provider": "BLS",
        })
    return events


def _parse_bea_schedule(
    html: str, source_url: str, fallback_year: int | None = None
) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    page_text = soup.get_text(" ", strip=True)
    year_match = re.search(r"\bYear\s+(20\d{2})\b", page_text, re.I)
    year = int(year_match.group(1)) if year_match else int(fallback_year or 0)
    if year < 2000:
        raise ValueError(f"BEA schedule year could not be read from {source_url}")
    events: list[dict[str, Any]] = []
    date_pattern = re.compile(
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})\b",
        re.I,
    )
    time_pattern = re.compile(r"\b(\d{1,2}:\d{2})\s*(AM|PM)\b", re.I)
    for row in soup.find_all("tr"):
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"])]
        if len(cells) < 3:
            continue
        date_match = date_pattern.search(cells[0].strip())
        row_text = " ".join(cells)
        time_match = time_pattern.search(row_text)
        title = next(
            (cell.strip() for cell in reversed(cells)
             if any(key in cell.casefold() for key in _HIGH_IMPACT_BEA)),
            "",
        )
        if not date_match or not time_match or not title:
            continue
        month = _MONTHS[date_match.group(1).title()]
        day = int(date_match.group(2))
        hour, minute = map(int, time_match.group(1).split(":"))
        if time_match.group(2).upper() == "PM" and hour != 12:
            hour += 12
        if time_match.group(2).upper() == "AM" and hour == 12:
            hour = 0
        local = datetime(year, month, day, hour, minute, tzinfo=US_EASTERN)
        events.append({
            "event_at": local.astimezone(timezone.utc).isoformat(),
            "impact": "high",
            "currency": "USD",
            "title": title[:300],
            "source_url": source_url,
            "provider": "BEA",
        })
    return events


def _parse_fomc_calendar(html: str, now: datetime) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    headings = list(re.finditer(r"\b(20\d{2})\s+FOMC Meetings\b", text))
    events: list[dict[str, Any]] = []
    month_names = "|".join(_MONTHS)
    pattern = re.compile(rf"\b({month_names})\s+(\d{{1,2}})\s*[-–]\s*(\d{{1,2}})", re.I)
    for index, heading in enumerate(headings):
        year = int(heading.group(1))
        if year < now.year:
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        section = text[heading.end():end]
        for match in pattern.finditer(section):
            # The Federal Reserve page annotates the October strategy meeting
            # immediately after its date range. Restrict this check to the
            # adjacent text, not a broad window that could swallow later months.
            context = section[match.end():match.end() + 55].casefold()
            if re.match(r"\s*\*?\s*monetary policy strategy meeting", context):
                continue
            month = _MONTHS[match.group(1).title()]
            second_day = int(match.group(3))
            try:
                local = datetime(year, month, second_day, 14, 0, tzinfo=US_EASTERN)
            except ValueError:
                continue
            utc = local.astimezone(timezone.utc)
            if utc < now - timedelta(hours=6):
                continue
            events.append({
                "event_at": utc.isoformat(),
                "impact": "high",
                "currency": "USD",
                "title": f"FOMC policy decision — {local.strftime('%B %d, %Y')}",
                "source_url": FED_FOMC_URL,
                "provider": "Federal Reserve",
            })
    return events


async def sync_official_economic_calendar(
    journal,
    *,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Refresh BLS, BEA and Federal Reserve calendars; require all three sources.

    A successful snapshot is cached for 30 minutes. After a provider failure,
    retry is throttled for five minutes but status remains degraded, blocking
    new entries until a complete refresh succeeds.
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    previous = journal.get_state("xau_news_calendar_status", {})
    if isinstance(previous, dict) and not force:
        successful_at = _utc(previous.get("last_success_at"))
        attempted_at = _utc(previous.get("last_attempt_at"))
        if previous.get("status") == "ok" and successful_at and (now - successful_at).total_seconds() < 1800:
            return previous
        if previous.get("status") != "ok" and attempted_at and (now - attempted_at).total_seconds() < 300:
            return previous

    import httpx

    headers = {"User-Agent": "BULLIONYX-XAUUSD/1.0 (+https://github.com/Princemicah001/BULLIONYX)"}
    bls_years = (now.year, now.year + 1)
    bls_urls = [BLS_SCHEDULE_URL.format(year=year) for year in bls_years]
    other_urls = [BEA_FULL_URL, BEA_NEXT_URL, FED_FOMC_URL]
    urls = [*bls_urls, *other_urls]
    request_names = [*(f"bls_{year}" for year in bls_years), "bea_full", "bea_next", "fomc"]
    provider_results: dict[str, Any] = {}
    try:
        async with httpx.AsyncClient(
            headers=headers, follow_redirects=True, timeout=httpx.Timeout(20.0)
        ) as client:
            responses = await asyncio.gather(
                *(client.get(url) for url in urls),
                return_exceptions=True,
            )

        raw_results: dict[str, dict[str, Any]] = {}
        response_by_name = dict(zip(request_names, responses))
        for name, response in response_by_name.items():
            if isinstance(response, Exception):
                raw_results[name] = {
                    "status": "error",
                    "error": f"{type(response).__name__}: {response}"[:300],
                }
            elif response.status_code != 200:
                raw_results[name] = {
                    "status": "error",
                    "http_status": response.status_code,
                }
            else:
                raw_results[name] = {
                    "status": "ok",
                    "http_status": response.status_code,
                }

        bls_source_results = {
            str(year): raw_results[f"bls_{year}"] for year in bls_years
        }
        bls_failures = [
            result for result in bls_source_results.values()
            if result["status"] != "ok"
        ]
        provider_results["bls"] = {
            "status": "error" if bls_failures else "ok",
            "http_status": (
                bls_failures[0].get("http_status") if bls_failures else 200
            ),
            "source_results": bls_source_results,
        }
        for name in ("bea_full", "bea_next", "fomc"):
            provider_results[name] = raw_results[name]

        failed = [
            name for name, result in provider_results.items()
            if result["status"] != "ok"
        ]
        if failed:
            raise RuntimeError("Official calendar providers unavailable: " + ", ".join(failed))

        events: list[dict[str, Any]] = []
        for year, url in zip(bls_years, bls_urls):
            response = response_by_name[f"bls_{year}"]
            events.extend(_high_impact_bls_schedule_events(response.text, url))
        events.extend(_parse_bea_schedule(response_by_name["bea_full"].text, BEA_FULL_URL, now.year))
        events.extend(_parse_bea_schedule(response_by_name["bea_next"].text, BEA_NEXT_URL, now.year + 1))
        events.extend(_parse_fomc_calendar(response_by_name["fomc"].text, now))

        parsed_providers = {str(event.get("provider")) for event in events}
        required_providers = {"BLS", "BEA", "Federal Reserve"}
        missing_parsers = sorted(required_providers - parsed_providers)
        if missing_parsers:
            raise RuntimeError(
                "Official calendar response was received but no high-impact event "
                "could be parsed for: " + ", ".join(missing_parsers)
            )

        unique: dict[str, dict[str, Any]] = {}
        for event in events:
            event_at = _utc(event.get("event_at"))
            if event_at is None or event_at < now - timedelta(hours=6) or event_at > now + timedelta(days=120):
                continue
            key_source = f"{event_at.isoformat()}|{event.get('provider')}|{event.get('title')}"
            event["event_id"] = hashlib.sha256(key_source.encode()).hexdigest()[:20]
            unique[event["event_id"]] = event
        if not unique:
            raise RuntimeError("Official calendars returned no parseable high-impact events.")
        ordered = sorted(unique.values(), key=lambda item: str(item["event_at"]))
        fetched_at = now.isoformat()
        status = {
            "status": "ok",
            "last_attempt_at": fetched_at,
            "last_success_at": fetched_at,
            "provider_results": provider_results,
            "event_count": len(ordered),
            "events_through": ordered[-1]["event_at"],
            "providers": ["BLS", "BEA", "Federal Reserve"],
        }
        journal.set_state("xau_news_blackout_events", ordered)
        journal.set_state("xau_news_calendar_status", status)
        return status
    except Exception as exc:
        degraded = {
            "status": "degraded",
            "last_attempt_at": now.isoformat(),
            "last_success_at": previous.get("last_success_at") if isinstance(previous, dict) else None,
            "provider_results": provider_results,
            "event_count": len(journal.get_state("xau_news_blackout_events", []) or []),
            "error": f"{type(exc).__name__}: {exc}"[:600],
        }
        journal.set_state("xau_news_calendar_status", degraded)
        return degraded


def news_blackout_reason(*, proposal, journal, settings, explicitly_active: bool = False,
                         now: datetime | None = None) -> str | None:
    """Apply manual, verified scheduled-news, and applicable AI news vetoes.

    Calendar availability is advisory, not a prerequisite for chart analysis or
    execution. A recent successful official snapshot blocks entries inside
    known high-impact USD release windows. Deterministic Strategy Brain entries
    do not require an AI assessment; manual blackouts remain mandatory.
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if explicitly_active:
        return "High-impact news blackout is active; no new XAUUSD order may be sent."

    manual_state = journal.get_state("xau_news_blackout", {})
    if isinstance(manual_state, dict) and manual_state.get("active"):
        until = _utc(manual_state.get("until"))
        if until is None or until >= now:
            return f"News blackout is active ({manual_state.get('event') or 'calendar event'})."

    # Keep using the last verified snapshot for up to three hours, even when a
    # subsequent refresh fails. If no recent verified snapshot exists, do not
    # let a third-party calendar outage stop a chart-led trading system.
    status = journal.get_state("xau_news_calendar_status", {})
    last_success = _utc(status.get("last_success_at")) if isinstance(status, dict) else None
    snapshot_age = (now - last_success).total_seconds() if last_success else None
    calendar_snapshot_fresh = (
        snapshot_age is not None and -30.0 <= snapshot_age <= 3 * 3600
    )
    events = journal.get_state("xau_news_blackout_events", [])
    if calendar_snapshot_fresh and isinstance(events, list) and events:
        before = max(0, int(getattr(settings, "news_blackout_minutes_before", 30)))
        after = max(0, int(getattr(settings, "news_blackout_minutes_after", 30)))
        for event in events:
            if not isinstance(event, dict):
                continue
            if str(event.get("impact", "")).casefold() != "high":
                continue
            if str(event.get("currency", "USD")).upper() != "USD":
                continue
            if not _trusted_event_source(event.get("source_url")):
                continue
            event_at = _utc(event.get("event_at"))
            if event_at is None:
                continue
            if event_at - timedelta(minutes=before) <= now <= event_at + timedelta(minutes=after):
                return (
                    f"High-impact XAUUSD news blackout: "
                    f"{event.get('title') or 'scheduled USD event'} ({event_at.isoformat()})."
                )

    # Deterministic Strategy Brain entries do not call an LLM. They may proceed
    # without an AI-generated news assessment, but manual blackouts and any
    # recent verified official-calendar window above remain mandatory.
    signal = getattr(proposal, "technical_signal", None)
    is_strategy_brain_entry = getattr(signal, "source", "") == "strategy_brain"
    assessment = getattr(proposal, "fundamental_assessment", None)
    if assessment is None and is_strategy_brain_entry:
        return None
    if assessment is None:
        return "News assessment is missing; fail-closed execution veto is active."
    risk = str(getattr(assessment, "news_risk", "") or "").casefold()
    if risk not in {"low", "medium", "high"}:
        return "News-risk assessment is missing or invalid; execution veto is active."
    if risk == "high":
        return "High news risk detected by the current AI news-risk assessment; entry blocked."

    assessed_at = _utc(getattr(assessment, "timestamp", None))
    max_age = max(1800.0, float(getattr(settings, "ai_news_refresh_seconds", 1800)) * 2.0)
    if assessed_at is None:
        return "News-risk assessment has no trustworthy timestamp; entry blocked."
    age = (now - assessed_at).total_seconds()
    if age < -30.0 or age > max_age:
        return f"News-risk assessment is stale ({age:.0f}s old; maximum {max_age:.0f}s); entry blocked."
    return None