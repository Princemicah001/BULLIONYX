"""Final deterministic high-impact news veto for XAUUSD execution.

Upcoming event times must be explicitly supplied by a trusted calendar source;
RSS article publication timestamps are not treated as scheduled event times.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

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


def news_blackout_reason(*, proposal, journal, settings, explicitly_active: bool = False,
                         now: datetime | None = None) -> str | None:
    """Return a blocking reason or None when the demo news checks pass.

    The optional shared calendar state is a list of:
      {event_at, impact='high', currency='USD', title, source_url}
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if explicitly_active:
        return "High-impact news blackout is active; no new XAUUSD order may be sent."

    state = journal.get_state("xau_news_blackout", {})
    if isinstance(state, dict) and state.get("active"):
        until = _utc(state.get("until"))
        if until is None or until >= now:
            return f"News blackout is active ({state.get('event') or 'calendar event'})."

    events = journal.get_state("xau_news_blackout_events", [])
    if isinstance(events, list):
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

    assessment = getattr(proposal, "fundamental_assessment", None)
    if assessment is None:
        return "News assessment is missing; fail-closed execution veto is active."
    risk = str(getattr(assessment, "news_risk", "") or "").casefold()
    if risk not in {"low", "medium", "high"}:
        return "News-risk assessment is missing or invalid; execution veto is active."
    if risk == "high":
        return "High news risk detected by the current verified research briefing; entry blocked."

    assessed_at = _utc(getattr(assessment, "timestamp", None))
    max_age = max(1800.0, float(getattr(settings, "ai_news_refresh_seconds", 1800)) * 2.0)
    if assessed_at is None:
        return "News-risk assessment has no trustworthy timestamp; entry blocked."
    age = (now - assessed_at).total_seconds()
    if age < -30.0 or age > max_age:
        return f"News-risk assessment is stale ({age:.0f}s old; maximum {max_age:.0f}s); entry blocked."
    return None
