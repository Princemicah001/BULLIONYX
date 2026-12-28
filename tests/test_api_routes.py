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



def test_remote_api_middleware_requires_valid_bearer_token():
    import asyncio
    from gie.security import LocalOrTokenAuthMiddleware

    async def downstream(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = LocalOrTokenAuthMiddleware(downstream, token_getter=lambda: "secret-token")

    async def request(client_host, headers):
        messages = []
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        async def send(message):
            messages.append(message)
        await middleware({
            "type": "http", "path": "/api/v1/search",
            "client": (client_host, 1234), "headers": headers,
        }, receive, send)
        return messages[0]["status"]

    assert asyncio.run(request("203.0.113.10", [])) == 401
    assert asyncio.run(request("203.0.113.10", [(b"authorization", b"Bearer wrong")])) == 403
    assert asyncio.run(request("203.0.113.10", [(b"authorization", b"Bearer secret-token")])) == 200
    assert asyncio.run(request("127.0.0.1", [(b"host", b"localhost:8001")])) == 200
    # A loopback tunnel agent with a public Host must still authenticate.
    assert asyncio.run(request("127.0.0.1", [(b"host", b"example.ngrok-free.app")])) == 401


def test_remote_websocket_auth_accepts_bearer_subprotocol():
    import asyncio
    from gie.security import LocalOrTokenAuthMiddleware

    async def downstream(scope, receive, send):
        await send({"type": "websocket.accept"})

    middleware = LocalOrTokenAuthMiddleware(downstream, token_getter=lambda: "secret-token")
    messages = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        messages.append(message)

    asyncio.run(middleware({
        "type": "websocket",
        "path": "/api/v1/stream",
        "client": ("203.0.113.10", 1234),
        "headers": [(b"sec-websocket-protocol", b"bullionyx-auth.secret-token")],
    }, receive, send))
    assert messages == [{"type": "websocket.accept"}]



def test_read_only_api_token_cannot_call_write_endpoints():
    import asyncio
    from gie.security import LocalOrTokenAuthMiddleware

    async def downstream(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = LocalOrTokenAuthMiddleware(
        downstream,
        token_getter=lambda: {"admin": "admin-secret", "read": "reader-secret"},
    )

    async def call(method, token):
        messages = []
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        async def send(message):
            messages.append(message)
        await middleware({
            "type": "http", "method": method, "path": "/api/v1/execute",
            "client": ("203.0.113.22", 9000),
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }, receive, send)
        return messages[0]["status"]

    assert asyncio.run(call("GET", "reader-secret")) == 200
    assert asyncio.run(call("POST", "reader-secret")) == 403
    assert asyncio.run(call("POST", "admin-secret")) == 200
