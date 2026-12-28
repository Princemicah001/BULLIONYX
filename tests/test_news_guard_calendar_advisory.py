from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from gie.trading.journal import TradeJournal
from gie.trading.news_guard import news_blackout_reason


def _proposal(now):
    return SimpleNamespace(
        fundamental_assessment=SimpleNamespace(
            news_risk="medium",
            timestamp=now,
        )
    )


def test_calendar_outage_does_not_block_chart_led_entry(tmp_path):
    now = datetime.now(timezone.utc)
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "calendar-unavailable.db",
    )
    journal.set_state("xau_news_calendar_status", {
        "status": "degraded",
        "last_success_at": None,
        "event_count": 0,
        "error": "BLS returned HTTP 403",
    })
    journal.set_state("xau_news_blackout_events", [])

    reason = news_blackout_reason(
        proposal=_proposal(now),
        journal=journal,
        settings=SimpleNamespace(
            news_blackout_minutes_before=30,
            news_blackout_minutes_after=30,
            ai_news_refresh_seconds=1800,
        ),
        now=now,
    )

    assert reason is None


def test_recent_verified_calendar_snapshot_still_blocks_known_event(tmp_path):
    now = datetime.now(timezone.utc)
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "calendar-cache.db",
    )
    journal.set_state("xau_news_calendar_status", {
        "status": "degraded",
        "last_success_at": now.isoformat(),
        "event_count": 1,
        "error": "A later refresh failed",
    })
    journal.set_state("xau_news_blackout_events", [{
        "event_at": (now + timedelta(minutes=5)).isoformat(),
        "impact": "high",
        "currency": "USD",
        "title": "CPI release",
        "source_url": "https://www.bls.gov/schedule/2027/home.htm",
    }])

    reason = news_blackout_reason(
        proposal=_proposal(now),
        journal=journal,
        settings=SimpleNamespace(
            news_blackout_minutes_before=30,
            news_blackout_minutes_after=30,
            ai_news_refresh_seconds=1800,
        ),
        now=now,
    )

    assert reason is not None
    assert "CPI release" in reason


def test_manual_blackout_still_blocks_when_calendar_is_unavailable(tmp_path):
    now = datetime.now(timezone.utc)
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "manual-blackout.db",
    )
    journal.set_state("xau_news_calendar_status", {
        "status": "degraded",
        "last_success_at": None,
    })
    journal.set_state("xau_news_blackout", {
        "active": True,
        "event": "Owner-defined blackout",
        "until": (now + timedelta(minutes=10)).isoformat(),
    })

    reason = news_blackout_reason(
        proposal=_proposal(now),
        journal=journal,
        settings=SimpleNamespace(
            news_blackout_minutes_before=30,
            news_blackout_minutes_after=30,
            ai_news_refresh_seconds=1800,
        ),
        now=now,
    )

    assert reason is not None
    assert "Owner-defined blackout" in reason
