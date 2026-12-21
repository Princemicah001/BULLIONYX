from __future__ import annotations

from types import SimpleNamespace

from gie import db


class FakeResult:
    def __init__(self, rows=None, one=None):
        self.rows = rows or []
        self.one = one

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.one


class FakeConnection:
    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [])

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params=None):
        self.calls.append((query, params))
        if self.results:
            return self.results.pop(0)
        return FakeResult()


def _settings():
    return SimpleNamespace(
        embedding_model="text-embedding-3-small",
        embedding_dimension=384,
        rag_fusion_k=60,
        rag_vector_weight=1.0,
        rag_text_weight=1.0,
        rag_max_per_document=2,
        rag_max_per_domain=3,
    )


def test_hybrid_search_filters_vectors_by_exact_model_and_dimensions(monkeypatch):
    connection = FakeConnection()
    monkeypatch.setattr(db, "connect", lambda: connection)
    monkeypatch.setattr(db, "get_settings", _settings)

    results = db.search_chunks(
        "gold real yields",
        [0.1] * 384,
        top_k=4,
    )

    assert results == []
    vector_query, vector_params = connection.calls[1]
    assert "c.metadata->>'embedding_model' = %s" in vector_query
    assert "c.metadata->>'embedding_dimensions' = %s" in vector_query
    assert "c.embedding IS NOT NULL" in vector_query
    assert "text-embedding-3-small" in vector_params
    assert "384" in vector_params
    assert connection.calls[2][0].find("to_tsvector") >= 0


def test_doi_scoped_hybrid_ranks_only_vectors_from_configured_model(monkeypatch):
    rows = [
        {
            "id": 1,
            "document_id": "paper-1",
            "chunk_index": 1,
            "heading": "Background",
            "content": "An introductory passage.",
            "vector_score": 0.15,
        },
        {
            "id": 2,
            "document_id": "paper-1",
            "chunk_index": 17,
            "heading": "VECM results",
            "content": "Table 4 coefficient estimates.",
            "vector_score": 0.85,
        },
    ]
    connection = FakeConnection([
        FakeResult(one={"id": "paper-1"}),
        FakeResult(rows=rows),
    ])
    monkeypatch.setattr(db, "connect", lambda: connection)
    monkeypatch.setattr(db, "get_settings", _settings)
    monkeypatch.setattr("gie.search.passage_intent_score", lambda *args: 0.2)

    results = db.search_chunks_for_doi(
        "10.47191/jefms/v8-i5-72",
        "Extract Table 4 estimates.",
        top_k=4,
        query_embedding=[0.1] * 384,
    )

    table_query, params = connection.calls[1]
    assert "c.metadata->>'embedding_model' = %s" in table_query
    assert "c.metadata->>'embedding_dimensions' = %s" in table_query
    assert "text-embedding-3-small" in params
    assert "384" in params
    assert results[0]["id"] == 2
    assert results[0]["match_mode"] == "doi_scoped_hybrid"
    assert results[0]["vector_rank"] == 1
    assert results[1]["vector_rank"] == 2
