from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from gie import db, embeddings
from gie.rag import retrieve


def test_embeddings_are_requested_in_batches_and_return_in_input_order(monkeypatch):
    calls = []

    class FakeEmbeddings:
        def create(self, **kwargs):
            calls.append(kwargs)
            values = kwargs["input"]
            # Deliberately return reversed indices; embed_texts must restore order.
            data = [
                SimpleNamespace(index=index, embedding=[float(index + 1)] * 384)
                for index in reversed(range(len(values)))
            ]
            return SimpleNamespace(data=data)

    settings = SimpleNamespace(
        embedding_api_key="embedding-key",
        embedding_base_url="https://api.openai.com/v1",
        embedding_model="text-embedding-3-small",
        embedding_dimension=384,
        embedding_batch_size=2,
        embedding_timeout_seconds=20,
    )
    monkeypatch.setattr(embeddings, "get_settings", lambda: settings)
    monkeypatch.setattr(embeddings, "_get_client", lambda: SimpleNamespace(embeddings=FakeEmbeddings()))

    vectors = embeddings.embed_texts(["passage one", "passage two", "passage three"])

    assert len(calls) == 2
    assert calls[0]["dimensions"] == 384
    assert calls[0]["model"] == "text-embedding-3-small"
    assert vectors[0][0] == 1.0
    assert vectors[1][0] == 2.0
    assert vectors[2][0] == 1.0
    assert all(len(vector) == 384 for vector in vectors)


def test_embeddings_reject_provider_dimension_mismatch(monkeypatch):
    class FakeEmbeddings:
        def create(self, **kwargs):
            return SimpleNamespace(
                data=[SimpleNamespace(index=0, embedding=[0.1] * 1536)]
            )

    settings = SimpleNamespace(
        embedding_api_key="embedding-key",
        embedding_base_url="https://api.openai.com/v1",
        embedding_model="wrong-dimension-model",
        embedding_dimension=384,
        embedding_batch_size=64,
        embedding_timeout_seconds=20,
    )
    monkeypatch.setattr(embeddings, "get_settings", lambda: settings)
    monkeypatch.setattr(embeddings, "_get_client", lambda: SimpleNamespace(embeddings=FakeEmbeddings()))

    with pytest.raises(RuntimeError, match="PostgreSQL expects 384"):
        embeddings.embed_texts(["passage"])


def test_retrieval_uses_pgvector_and_lexical_hybrid_when_embeddings_are_configured(monkeypatch):
    captured = {}

    settings = SimpleNamespace(
        embedding_api_key="embedding-key",
        embedding_model="text-embedding-3-small",
        rag_top_k=8,
    )
    monkeypatch.setattr("gie.config.get_settings", lambda: settings)
    monkeypatch.setattr(embeddings, "embeddings_configured", lambda: True)
    monkeypatch.setattr(embeddings, "embed_query", lambda text: [0.25] * 384)

    def hybrid(query, vector, top_k, filters):
        captured.update(query=query, vector=vector, top_k=top_k, filters=filters)
        return [{"id": 10, "content": "Dense and lexical result", "vector_rank": 1}]

    def forbidden(*args, **kwargs):
        raise AssertionError("Lexical-only path must not run when vector search succeeds")

    monkeypatch.setattr(db, "search_chunks", hybrid)
    monkeypatch.setattr(db, "search_chunks_lexical", forbidden)

    rows = retrieve(
        "What about 2020?",
        top_k=5,
        history=[{"role": "user", "content": "How did real yields relate to gold?"}],
        search_query="How did real yields relate to gold during 2020?",
    )

    assert rows[0]["id"] == 10
    assert captured["query"].endswith("during 2020?")
    assert captured["vector"] == [0.25] * 384
    assert captured["top_k"] == 5


def test_retrieval_falls_back_to_gin_when_vector_provider_fails(monkeypatch):
    captured = {}

    settings = SimpleNamespace(
        embedding_api_key="embedding-key",
        embedding_model="text-embedding-3-small",
        rag_top_k=8,
    )
    monkeypatch.setattr("gie.config.get_settings", lambda: settings)
    monkeypatch.setattr(embeddings, "embeddings_configured", lambda: True)

    def fail_embedding(query):
        raise RuntimeError("simulated embedding service outage")

    def forbidden(*args, **kwargs):
        raise AssertionError("Hybrid search must not run without a query vector")

    monkeypatch.setattr(embeddings, "embed_query", fail_embedding)
    monkeypatch.setattr(db, "search_chunks", forbidden)
    monkeypatch.setattr(
        db,
        "search_chunks_lexical",
        lambda query, top_k, filters: captured.update(query=query) or [{"id": 11}],
    )

    rows = retrieve("Gold and real yields", top_k=4)

    assert rows[0]["id"] == 11
    assert captured["query"] == "Gold and real yields"



def test_doi_scoped_retrieval_uses_dense_query_vector_when_configured(monkeypatch):
    captured = {}

    settings = SimpleNamespace(
        embedding_api_key="embedding-key",
        embedding_model="text-embedding-3-small",
        rag_top_k=8,
    )
    monkeypatch.setattr("gie.config.get_settings", lambda: settings)
    monkeypatch.setattr(embeddings, "embeddings_configured", lambda: True)
    monkeypatch.setattr(embeddings, "embed_query", lambda text: [0.5] * 384)

    def by_doi(doi, query, top_k, filters, query_embedding=None):
        captured.update(
            doi=doi,
            query=query,
            top_k=top_k,
            filters=filters,
            query_embedding=query_embedding,
        )
        return [{
            "id": 20,
            "document_id": "target-paper",
            "content": "Target paper passage",
            "match_mode": "doi_scoped_hybrid",
            "vector_rank": 1,
        }]

    monkeypatch.setattr(db, "search_chunks_for_doi", by_doi)
    monkeypatch.setattr(
        db,
        "search_chunks",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("Corpus-wide hybrid retrieval must not run for explicit DOI.")
        ),
    )

    rows = retrieve(
        "According to DOI 10.47191/jefms/v8-i5-72, explain Table 4.",
        top_k=5,
    )

    assert rows[0]["document_id"] == "target-paper"
    assert captured["doi"] == "10.47191/jefms/v8-i5-72"
    assert captured["query_embedding"] == [0.5] * 384
    assert captured["top_k"] == 5
