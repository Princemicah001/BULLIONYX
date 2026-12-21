from __future__ import annotations

import json
import sys
from types import SimpleNamespace

from gie import rag


def _settings():
    return SimpleNamespace(
        llm_api_key="test-key",
        llm_model="openai/gpt-oss-20b",
        llm_base_url="https://api.groq.com/openai/v1",
        rag_llm_timeout_seconds=10,
        rag_min_score=0.0,
        rag_context_char_limit=12000,
        embedding_api_key="",
    )


def test_router_answers_normal_conversation_without_retrieval(monkeypatch):
    class FakeCompletions:
        def create(self, **kwargs):
            assert kwargs["response_format"]["type"] == "json_schema"
            assert kwargs["messages"][-1]["content"] == "Thanks, that helps."
            payload = {
                "route": "conversation",
                "search_query": "",
                "answer": "You're welcome. We can take the next step whenever you're ready.",
            }
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
            )

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=FakeOpenAI))
    route, client, elapsed, error = rag._route_request(
        "Thanks, that helps.",
        [{"role": "user", "content": "Explain the VECM table."}],
        _settings(),
    )

    assert route["route"] == "conversation"
    assert "You're welcome" in route["answer"]
    assert route["search_query"] == ""
    assert client is not None
    assert elapsed >= 0
    assert error is None


def test_router_rewrites_contextual_research_followup(monkeypatch):
    captured = {}

    class FakeCompletions:
        def create(self, **kwargs):
            captured["messages"] = kwargs["messages"]
            payload = {
                "route": "research",
                "search_query": "US real yields and XAU/USD gold returns during 2020",
                "answer": "",
            }
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
            )

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=FakeOpenAI))
    route, client, _, error = rag._route_request(
        "What about 2020?",
        [
            {"role": "user", "content": "How do US real yields influence XAU/USD?"},
            {"role": "assistant", "content": "The retrieved studies suggest an inverse relationship."},
        ],
        _settings(),
    )

    assert route["route"] == "research"
    assert "real yields" in route["search_query"]
    assert "2020" in route["search_query"]
    assert any(
        item.get("content") == "How do US real yields influence XAU/USD?"
        for item in captured["messages"]
    )
    assert client is not None
    assert error is None


def test_explicit_doi_forces_research_route(monkeypatch):
    class FakeCompletions:
        def create(self, **kwargs):
            payload = {
                "route": "conversation",
                "search_query": "",
                "answer": "I can explain that paper.",
            }
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
            )

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=FakeOpenAI))
    route, _, _, error = rag._route_request(
        "According to DOI 10.47191/jefms/v8-i5-72, what is in Table 4?",
        [],
        _settings(),
    )

    assert route["route"] == "research"
    assert "10.47191/jefms/v8-i5-72" in route["search_query"]
    assert route["answer"] == ""
    assert error is None


def test_answer_conversation_route_never_calls_retrieval_or_final_rag_synthesis(monkeypatch):
    settings = _settings()
    monkeypatch.setattr("gie.config.get_settings", lambda: settings)
    monkeypatch.setattr(
        rag,
        "_route_request",
        lambda *args, **kwargs: (
            {
                "route": "conversation",
                "search_query": "",
                "answer": "You're welcome.",
            },
            object(),
            125.0,
            None,
        ),
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("Conversation-only turns must not retrieve the research corpus.")

    monkeypatch.setattr(rag, "retrieve", forbidden)
    result = rag.answer("Thanks.")

    assert result["answer"] == "You're welcome."
    assert result["route"] == "conversation"
    assert result["answer_method"] == "conversation"
    assert result["sources"] == []
    assert result["llm_used"] is True
    assert result["performance"]["router_ms"] == 125.0


def test_answer_uses_router_search_query_for_retrieval(monkeypatch):
    settings = _settings()
    monkeypatch.setattr("gie.config.get_settings", lambda: settings)
    monkeypatch.setattr(
        rag,
        "_route_request",
        lambda *args, **kwargs: (
            {
                "route": "research",
                "search_query": "US real yields gold returns 2020",
                "answer": "",
            },
            None,
            55.0,
            "test-router-fallback",
        ),
    )
    captured = {}

    def fake_retrieve(query, top_k, filters, history, search_query=None):
        captured.update(query=query, top_k=top_k, filters=filters, history=history, search_query=search_query)
        return []

    monkeypatch.setattr(rag, "retrieve", fake_retrieve)
    result = rag.answer(
        "What about 2020?",
        top_k=6,
        history=[{"role": "user", "content": "How do US real yields influence gold?"}],
    )

    assert captured["query"] == "What about 2020?"
    assert captured["search_query"] == "US real yields gold returns 2020"
    assert result["route"] == "research"
    assert result["search_query"] == "US real yields gold returns 2020"



def test_fallback_router_rewrites_short_followup_from_chat_history():
    route = rag._fallback_route(
        "What about 2020?",
        [{"role": "user", "content": "How do US real yields influence XAU/USD?"}],
    )

    assert route["route"] == "research"
    assert "US real yields" in route["search_query"]
    assert "XAU/USD" in route["search_query"]
    assert "2020" in route["search_query"]



def test_full_research_turn_routes_retrieves_and_synthesizes_evidence(monkeypatch):
    calls = []
    captured = {}
    final_text = "The retrieved study reports an inverse relationship in its sample. [S1]"

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            if kwargs.get("response_format", {}).get("type") == "json_schema":
                payload = {
                    "route": "research",
                    "search_query": "US real yields and XAU/USD gold returns during 2020",
                    "answer": "",
                }
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
                )

            captured["messages"] = kwargs["messages"]
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=final_text))]
            )

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=FakeCompletions())

    evidence = {
        "id": 31,
        "document_id": "doc-1",
        "title": "Gold and real yields",
        "canonical_url": "https://example.org/gold-real-yields",
        "original_url": "https://example.org/gold-real-yields",
        "doi": "10.1000/gold-real-yields",
        "author": "A Author",
        "published_at": "2024-01-01",
        "source_name": "Example Journal",
        "source_domain": "example.org",
        "source_category": "journal",
        "document_type": "article",
        "content_type": "application/pdf",
        "score_total": 85,
        "score_band": "A",
        "rights_review": "permission_granted",
        "evidence_scope": "full_text",
        "heading": "Empirical results",
        "chunk_index": 12,
        "combined_score": 0.91,
        "content": (
            "The study examines XAU/USD returns and US real yields during 2020. "
            "It reports an inverse relationship over the sample."
        ),
    }

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=FakeOpenAI))
    monkeypatch.setattr("gie.config.get_settings", _settings)
    monkeypatch.setattr(rag, "retrieve", lambda *args, **kwargs: (
        captured.update(retrieval_kwargs=kwargs) or [evidence]
    ))

    result = rag.answer(
        "What about 2020?",
        history=[
            {"role": "user", "content": "How do US real yields influence XAU/USD?"},
            {"role": "assistant", "content": "Earlier we discussed the evidence base."},
        ],
    )

    assert len(calls) == 2
    assert result["route"] == "research"
    assert result["answer_method"] == "groq_evidence_synthesis"
    assert result["llm_used"] is True
    assert result["router_llm_used"] is True
    assert result["search_query"] == "US real yields and XAU/USD gold returns during 2020"
    assert captured["retrieval_kwargs"]["search_query"] == result["search_query"]
    assert "What about 2020?" in captured["messages"][-1]["content"]
    assert "[S1]" in captured["messages"][-1]["content"]
    assert "inverse relationship over the sample" in captured["messages"][-1]["content"]
    assert any(
        item.get("content") == "How do US real yields influence XAU/USD?"
        for item in captured["messages"]
    )
    assert result["answer"] == final_text
    assert result["citation_validation"]["valid"] is True
    assert result["performance"]["router_ms"] >= 0



def test_router_short_circuits_plain_greetings_before_groq(monkeypatch):
    class ForbiddenOpenAI:
        def __init__(self, **kwargs):
            raise AssertionError("A plain greeting must not construct a Groq client.")

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=ForbiddenOpenAI))

    for greeting in ("hi", "Hello!", "HEY", "good morning", "Thanks."):
        route, client, elapsed, error = rag._route_request(greeting, [], _settings())

        assert route["route"] == "conversation"
        assert route["search_query"] == ""
        assert route["answer"]
        assert client is None
        assert elapsed == 0.0
        assert error is None


def test_plain_greeting_works_without_groq_configuration(monkeypatch):
    class ForbiddenOpenAI:
        def __init__(self, **kwargs):
            raise AssertionError("The offline greeting path must not import/use Groq.")

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=ForbiddenOpenAI))
    settings = _settings()
    settings.llm_api_key = ""
    settings.llm_model = ""

    route, client, elapsed, error = rag._route_request("Hi", [], settings)

    assert route == {
        "route": "conversation",
        "search_query": "",
        "answer": "Hello. What would you like to explore today?",
    }
    assert client is None
    assert elapsed == 0.0
    assert error is None
