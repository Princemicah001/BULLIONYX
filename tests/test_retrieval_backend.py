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
    monkeypatch.setattr(embeddings, "embeddings_configured", lambda: False)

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
    monkeypatch.setattr(embeddings, "embeddings_configured", lambda: False)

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



def test_retrieve_routes_explicit_doi_to_document_scoped_search(monkeypatch):
    captured = {}

    def by_doi(doi, query, top_k, filters):
        captured.update(doi=doi, query=query, top_k=top_k, filters=filters)
        return [{"id": 7, "document_id": "target-paper", "content": "Table 4"}]

    def forbidden(*args, **kwargs):
        raise AssertionError("Corpus-wide search must not run for an explicit DOI hit")

    monkeypatch.setattr(db, "search_chunks_for_doi", by_doi)
    monkeypatch.setattr(db, "search_chunks_lexical", forbidden)
    monkeypatch.setattr(embeddings, "embeddings_configured", lambda: False)

    query = "According to DOI 10.47191/jefms/v8-i5-72, extract Table 4."
    rows = retrieve(query, top_k=6)

    assert rows[0]["document_id"] == "target-paper"
    assert captured["doi"] == "10.47191/jefms/v8-i5-72"
    assert captured["top_k"] == 6


def test_retrieve_resolves_paper_doi_from_user_history(monkeypatch):
    captured = {}

    def by_doi(doi, query, top_k, filters):
        captured["doi"] = doi
        return [{"id": 8, "document_id": "target-paper", "content": "Methodology"}]

    def forbidden(*args, **kwargs):
        raise AssertionError("Lexical fallback must not run when history resolves DOI")

    monkeypatch.setattr(db, "search_chunks_for_doi", by_doi)
    monkeypatch.setattr(db, "search_chunks_lexical", forbidden)
    monkeypatch.setattr(embeddings, "embeddings_configured", lambda: False)

    rows = retrieve(
        "According to the paper, what does Table 4 report?",
        history=[{
            "role": "user",
            "content": "Please analyze DOI 10.47191/jefms/v8-i5-72."
        }],
    )

    assert rows[0]["document_id"] == "target-paper"
    assert captured["doi"] == "10.47191/jefms/v8-i5-72"
