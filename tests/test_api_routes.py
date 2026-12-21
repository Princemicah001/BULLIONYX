from types import SimpleNamespace

from gie import api


def test_api_ask_delegates_to_shared_rag_orchestrator(monkeypatch):
    captured = {}

    def fake_answer(question, top_k, filters, history):
        captured.update(
            question=question,
            top_k=top_k,
            filters=filters,
            history=history,
        )
        return {"answer": "Evidence-grounded answer.", "llm_used": False}

    monkeypatch.setattr(api, "answer", fake_answer)
    request = api.AskRequest(
        question="Explain gold and real yields.",
        top_k=6,
        filters=api.RetrievalFilters(min_document_score=60),
        history=[{"role": "user", "content": "Earlier context"}],
    )

    result = api.ask(request)

    assert result["answer"] == "Evidence-grounded answer."
    assert captured["question"] == request.question
    assert captured["top_k"] == 6
    assert captured["filters"] == {"min_document_score": 60.0}
    assert captured["history"] == request.history


def test_api_search_exposes_passage_provenance_and_match_mode(monkeypatch):
    monkeypatch.setattr(
        api,
        "retrieve",
        lambda *args, **kwargs: [{
            "id": 19,
            "document_id": "doc-1",
            "chunk_index": 17,
            "match_mode": "doi_scoped",
            "title": "VECM paper",
            "canonical_url": "https://example.org/paper",
            "doi": "10.1000/example",
            "author": "A Author",
            "published_at": "2025-01-01",
            "source_name": "Example Journal",
            "heading": "VECM results",
            "content": "D(KURS) coefficient evidence.",
            "combined_score": 1.4,
            "section_boost": 0.8,
            "text_rank": 1,
            "vector_rank": None,
            "score_total": 82,
            "content_type": "application/pdf",
            "evidence_scope": "full_text",
            "rights_review": "permission_granted",
        }],
    )

    result = api.search(api.SearchRequest(query="Table 4", top_k=3))

    assert result[0]["chunk_index"] == 17
    assert result[0]["match_mode"] == "doi_scoped"
    assert result[0]["section_boost"] == 0.8
    assert result[0]["evidence_scope"] == "full_text"


def test_api_health_reports_rag_modes_without_exposing_credentials(monkeypatch):
    monkeypatch.setattr(
        api,
        "stats",
        lambda: {
            "rag_ready_documents": 42,
            "chunks": 1200,
            "documents_waiting_for_index": 8,
        },
    )
    monkeypatch.setattr(
        api,
        "get_settings",
        lambda: SimpleNamespace(
            llm_api_key="",
            llm_model="openai/gpt-oss-20b",
            llm_provider="groq",
        ),
    )

    result = api.health()

    assert result["status"] == "ok"
    assert result["database"] == "connected"
    assert result["llm_configured"] is False
    assert result["answer_modes"] == [
        "conversation",
        "deterministic_structured_extraction",
        "retrieval_only_evidence",
    ]
    assert result["rag_ready_documents"] == 42
    assert "api_key" not in result
