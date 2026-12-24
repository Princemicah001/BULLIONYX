import asyncio

import pytest
from fastapi import HTTPException

from gie.trading import dashboard


class FakeJournal:
    def __init__(self):
        self.state = {}

    def get_state(self, key, default=None):
        return self.state.get(key, default)

    def set_state(self, key, value):
        self.state[key] = value


def test_chat_request_supports_live_context_items():
    request = dashboard.AIChatRequest(message="Review XAUUSD.", context_items=["market", "positions", "journal"])
    assert request.context_items == ["market", "positions", "journal"]


def test_owner_chat_persists_answer_and_passes_selected_context(monkeypatch):
    journal = FakeJournal()
    captured = {}

    class FakeAnalyst:
        def __init__(self, settings, journal=None):
            pass

        async def chat(self, message, history, context):
            captured.update(message=message, history=history, context=context)
            return "XAUUSD is currently under review."

    async def fake_context():
        return {
            "live": {
                "quote": {"bid": 2600.1, "ask": 2600.3},
                "positions": [{"ticket": 7, "symbol": "XAUUSD", "floating_pnl": 4.2}],
            },
            "latest_analysis": {"action": "no_trade"},
            "recent_trades": [{"trade_id": "T-1", "symbol": "XAUUSD"}],
            "activity_log": [{"category": "NO_ENTRY", "title": "Waiting"}],
        }

    monkeypatch.setattr(dashboard, "get_journal", lambda: journal)
    monkeypatch.setattr(dashboard, "get_settings", lambda: object())
    monkeypatch.setattr(dashboard, "_ai_operational_context", fake_context)
    monkeypatch.setattr(dashboard, "AITradingAnalyst", FakeAnalyst)
    monkeypatch.setattr(dashboard, "_ai_chat_lock", asyncio.Lock())
    result = asyncio.run(dashboard.ai_chat(dashboard.AIChatRequest(
        message="Review the current exposure.",
        context_items=["market", "positions", "journal"],
    )))

    assert result["answer"] == "XAUUSD is currently under review."
    assert result["context_items"] == ["market", "positions", "journal"]
    assert captured["context"]["selected_context"]["market_snapshot"]["quote"]["bid"] == 2600.1
    assert captured["context"]["selected_context"]["open_positions"][0]["ticket"] == 7
    assert captured["context"]["selected_context"]["recent_trades"][0]["trade_id"] == "T-1"
    assert [row["role"] for row in journal.get_state("ai_chat_history")[-2:]] == ["user", "assistant"]


def test_owner_chat_rejects_unsupported_context_before_runtime_access(monkeypatch):
    monkeypatch.setattr(dashboard, "get_journal", lambda: (_ for _ in ()).throw(AssertionError("unexpected access")))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(dashboard.ai_chat(dashboard.AIChatRequest(message="Review XAUUSD.", context_items=["image"])))
    assert exc.value.status_code == 400


def test_clear_chat_history_deletes_server_thread(monkeypatch):
    journal = FakeJournal()
    journal.set_state("ai_chat_history", [{"role": "user", "content": "old"}])
    monkeypatch.setattr(dashboard, "get_journal", lambda: journal)
    monkeypatch.setattr(dashboard, "_ai_chat_lock", asyncio.Lock())
    result = asyncio.run(dashboard.clear_ai_chat_history())
    assert result == {"cleared": True, "messages": []}
    assert journal.get_state("ai_chat_history") == []
