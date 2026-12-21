from __future__ import annotations

import json

import pytest

from scripts.chat_server import parse_chat_request


def test_chat_request_accepts_short_queries_supported_by_retrieval():
    question, top_k, history = parse_chat_request(
        json.dumps({"question": "COT?", "top_k": 8}).encode()
    )
    assert question == "COT?"
    assert top_k == 8
    assert history == []


def test_chat_request_rejects_single_character_question():
    with pytest.raises(ValueError, match="2 to 4,000"):
        parse_chat_request(b'{"question":"x"}')


def test_chat_request_caps_top_k_and_history():
    history = [
        {"role": "user", "content": f"q{i}"}
        for i in range(12)
    ]
    question, top_k, cleaned = parse_chat_request(
        json.dumps({"question": "gold", "top_k": 99, "history": history}).encode()
    )
    assert question == "gold"
    assert top_k == 20
    assert len(cleaned) == 8


def test_chat_request_rejects_invalid_json():
    with pytest.raises(ValueError, match="valid UTF-8 JSON"):
        parse_chat_request(b"{not-json")


def test_chat_request_rejects_non_object_json():
    with pytest.raises(ValueError, match="must be an object"):
        parse_chat_request(b'["gold"]')


def test_chat_request_rejects_oversized_body():
    with pytest.raises(ValueError, match="64 KB"):
        parse_chat_request(b"x" * (64 * 1024 + 1))



def test_chat_endpoint_allows_structured_extraction_without_groq(monkeypatch):
    import http.client
    import threading
    from http.server import ThreadingHTTPServer
    from types import SimpleNamespace

    from scripts import chat_server

    monkeypatch.setattr(
        chat_server,
        "get_settings",
        lambda: SimpleNamespace(llm_api_key="", llm_model=""),
    )

    def deterministic_answer(question, top_k, history, on_token, on_status=None):
        answer = "| Predictor | Coefficient |\\n|---|---:|\\n| BI rate | -0.024848 |"
        if on_status:
            on_status("Searching the research corpus")
        if on_token:
            on_token(answer)
        return {
            "answer": answer,
            "sources": [],
            "llm_used": False,
            "answer_method": "deterministic_vecm_table_extraction",
            "performance": {"retrieval_ms": 1.0, "generation_ms": 0.0},
        }

    monkeypatch.setattr(chat_server, "rag_answer", deterministic_answer)

    server = ThreadingHTTPServer(("127.0.0.1", 0), chat_server.Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)

    try:
        payload = {
            "question": "Extract the BI rate from Table 4.",
            "top_k": 8,
            "history": [],
        }
        connection.request(
            "POST",
            "/api/chat",
            body=json.dumps(payload),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        body = response.read().decode("utf-8")
        events = [json.loads(line) for line in body.splitlines() if line.strip()]

        assert response.status == 200
        assert any(event["type"] == "status" for event in events)
        assert any(event["type"] == "token" for event in events)
        done = next(event["result"] for event in events if event["type"] == "done")
        assert done["llm_used"] is False
        assert done["answer_method"] == "deterministic_vecm_table_extraction"
        assert "-0.024848" in done["answer"]
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)



def test_chat_liveness_is_database_independent_and_readiness_is_explicit(monkeypatch):
    import http.client
    import threading
    from http.server import ThreadingHTTPServer
    from types import SimpleNamespace

    from scripts import chat_server

    corpus = {
        "vectorized_chunks": 12,
        "chunks_missing_embeddings": 20,
        "chunks_needing_embeddings": 20,
        "rag_ready_documents": 7,
        "chunks": 32,
        "documents_waiting_for_index": 3,
    }
    db_calls = []

    def fake_stats():
        db_calls.append("stats")
        return corpus

    settings = SimpleNamespace(
        llm_api_key="test-key",
        llm_model="openai/gpt-oss-20b",
        embedding_model="test-embedding",
        embedding_dimension=384,
    )
    monkeypatch.setattr(chat_server, "get_settings", lambda: settings)
    monkeypatch.setattr(chat_server, "embeddings_configured", lambda: True)
    monkeypatch.setattr(chat_server, "stats", fake_stats)

    server = ThreadingHTTPServer(("127.0.0.1", 0), chat_server.Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get_json(path):
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_port, timeout=5
        )
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            return response.status, payload
        finally:
            connection.close()

    try:
        status_code, health = get_json("/api/health")
        assert status_code == 200
        assert health["status"] == "alive"
        assert health["database"] == "not_checked"
        assert health["database_readiness_endpoint"] == "/api/health/ready"
        assert db_calls == []

        status_code, readiness = get_json("/api/health/ready")
        assert status_code == 200
        assert readiness["status"] == "ready"
        assert readiness["database"] == "connected"
        assert readiness["rag_ready_documents"] == 7
        assert db_calls == ["stats"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
