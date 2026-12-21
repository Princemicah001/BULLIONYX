from __future__ import annotations

from types import SimpleNamespace

from gie import pipeline


def test_index_documents_embeds_new_passages_when_provider_is_configured(monkeypatch):
    row = {
        "id": "document-1",
        "title": "Gold and real yields",
        "canonical_url": "https://example.org/paper",
        "published_at": "2024-01-01",
        "author": "A Author",
        "score_total": 80,
        "document_type": "article",
        "content_type": "application/pdf",
        "index_scope": "full_text",
        "index_text": "A study examines gold and real yields. " * 40,
    }
    monkeypatch.setattr(pipeline, "docs_for_index", lambda limit: [row])
    monkeypatch.setattr(pipeline, "get_settings", lambda: SimpleNamespace(
        embedding_model="text-embedding-3-small",
        embedding_dimension=384,
    ))
    monkeypatch.setattr(pipeline, "embeddings_configured", lambda: True, raising=False)
    monkeypatch.setattr("gie.embeddings.embeddings_configured", lambda: True)

    captured = {}

    def fake_embed(texts):
        captured["texts"] = texts
        return [[0.01] * 384 for _ in texts]

    def fake_save(document_id, chunks):
        captured["document_id"] = document_id
        captured["chunks"] = chunks
        return len(chunks)

    monkeypatch.setattr("gie.embeddings.embed_texts", fake_embed)
    monkeypatch.setattr(pipeline, "save_chunks", fake_save)

    result = pipeline.index_documents(limit=10)

    assert result["documents_indexed"] == 1
    assert result["chunks_indexed"] > 0
    assert result["vectorized_chunks"] == result["chunks_indexed"]
    assert captured["document_id"] == "document-1"
    assert captured["chunks"][0]["embedding"] == [0.01] * 384
    assert captured["chunks"][0]["metadata"]["embedding_model"] == "text-embedding-3-small"


def test_vectorize_chunks_resumes_until_no_unembedded_chunks_remain(monkeypatch):
    settings = SimpleNamespace(
        embedding_model="text-embedding-3-small",
        embedding_api_key="embedding-key",
        embedding_dimension=384,
    )
    monkeypatch.setattr("gie.config.get_settings", lambda: settings)
    monkeypatch.setattr("gie.embeddings.embeddings_configured", lambda: True)

    batches = [
        [{"id": 1, "search_text": "passage one"}, {"id": 2, "search_text": "passage two"}],
        [{"id": 3, "search_text": "passage three"}],
        [],
    ]
    calls = []

    def get_chunks(model, dimensions, limit):
        calls.append((model, dimensions, limit))
        return batches.pop(0) if batches else []

    updated = []

    def update(items, model):
        updated.extend(items)
        return len(items)

    monkeypatch.setattr("gie.db.chunks_for_embedding", get_chunks)
    monkeypatch.setattr("gie.db.update_chunk_embeddings", update)
    monkeypatch.setattr(
        "gie.embeddings.embed_texts",
        lambda texts: [[0.1] * 384 for _ in texts],
    )

    result = pipeline.vectorize_chunks(batch_size=2)

    assert result == {"chunks_vectorized": 3, "batches": 2, "remaining": 0}
    assert len(updated) == 3
    assert all(len(item["embedding"]) == 384 for item in updated)
    assert calls == [
        ("text-embedding-3-small", 384, 2),
        ("text-embedding-3-small", 384, 2),
        ("text-embedding-3-small", 384, 2),
        ("text-embedding-3-small", 384, 1),
    ]
