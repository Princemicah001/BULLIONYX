import pytest

from gie import db, embeddings
from gie.rag import retrieve


def test_rag_retrieval_uses_postgres_full_text_without_query_embeddings(monkeypatch):
    captured = {}

    def lexical(query, top_k, filters):
        captured.update(query=query, top_k=top_k, filters=filters)
        return [{"id": 1, "content": "Gold and real rates."}]

    def forbidden(*args, **kwargs):
        raise AssertionError("Legacy vector/embedding retrieval must not run")

    monkeypatch.setattr(db, "search_chunks_lexical", lexical)
    monkeypatch.setattr(db, "search_chunks", forbidden)
    monkeypatch.setattr(embeddings, "embed_query", forbidden)

    rows = retrieve("How do real yields affect gold?", top_k=6)

    assert rows[0]["id"] == 1
    assert captured["top_k"] == 6
    assert "real yields affect gold" in captured["query"]


def test_short_followup_only_expands_when_a_prior_user_turn_exists(monkeypatch):
    captured = {}

    def lexical(query, top_k, filters):
        captured["query"] = query
        return []

    monkeypatch.setattr(db, "search_chunks_lexical", lexical)

    retrieve(
        "What about 2020?",
        history=[{"role": "user", "content": "Explain real yields and XAUUSD."}],
    )
    assert "real yields and XAUUSD" in captured["query"]

    retrieve(
        "COT positioning?",
        history=[{"role": "user", "content": "Explain real yields and XAUUSD."}],
    )
    assert captured["query"] == "COT positioning?"
