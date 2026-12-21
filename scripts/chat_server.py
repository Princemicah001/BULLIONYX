#!/usr/bin/env python3
"""Lightweight local BULLIONYX research chat server.

The research corpus is the knowledge base: each request retrieves indexed
passages from PostgreSQL and sends the bounded evidence context to Groq.
No corpus monitor, progress polling, ingestion or indexing work runs here.

Run from the repository root:
    .venv/bin/python scripts/chat_server.py
Open http://127.0.0.1:8050
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from gie.config import get_settings
from gie.db import stats
from gie.embeddings import embeddings_configured
from gie.rag import answer as rag_answer

try:
    from .chat_ui import CHAT_HTML
except ImportError:
    from chat_ui import CHAT_HTML

HOST = "127.0.0.1"
PORT = 8050
MAX_BODY_BYTES = 64 * 1024


def parse_chat_request(raw_body: bytes) -> tuple[str, int, list[dict[str, str]]]:
    """Validate and bound a chat request before retrieval or model invocation."""
    if not raw_body or len(raw_body) > MAX_BODY_BYTES:
        raise ValueError("Request body must be between 1 byte and 64 KB.")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Request body must contain valid UTF-8 JSON.") from exc

    if not isinstance(payload, dict):
        raise ValueError("JSON body must be an object.")

    question = str(payload.get("question") or "").strip()
    if len(question) < 2 or len(question) > 4000:
        raise ValueError("Question must contain 2 to 4,000 characters.")

    try:
        top_k = int(payload.get("top_k") or 8)
    except (TypeError, ValueError) as exc:
        raise ValueError("top_k must be an integer between 1 and 20.") from exc
    top_k = max(1, min(top_k, 20))

    raw_history = payload.get("history") or []
    if not isinstance(raw_history, list):
        raise ValueError("History must be a list.")

    history: list[dict[str, str]] = []
    for item in raw_history[-8:]:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = str(item.get("content") or "").strip()
        if role in {"user", "assistant"} and content:
            history.append({"role": role, "content": content[:3000]})

    return question, top_k, history


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep the local terminal quiet; application errors are returned to chat.
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        self._send(
            status,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def do_GET(self) -> None:
        if self.path in {"/", "/chat", "/chat/"}:
            self._send(200, CHAT_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if self.path == "/api/health":
            # Liveness/configuration only: do not open PostgreSQL or count corpus rows.
            settings = get_settings()
            llm_configured = bool(settings.llm_api_key.strip() and settings.llm_model.strip())
            embedding_configured = embeddings_configured()
            self._send_json(200, {
                "ok": True,
                "status": "alive",
                "service": "bullionyx-chat",
                "database": "not_checked",
                "database_readiness_endpoint": "/api/health/ready",
                "llm_configured": llm_configured,
                "model": settings.llm_model if llm_configured else None,
                "embedding_configured": embedding_configured,
                "embedding_model": getattr(settings, "embedding_model", None) if embedding_configured else None,
                "embedding_dimensions": getattr(settings, "embedding_dimension", 384),
                "retrieval": "on_demand",
            })
            return
        if self.path == "/api/health/ready":
            # Explicit, potentially expensive readiness check for diagnostics/monitoring.
            settings = get_settings()
            try:
                corpus = stats()
            except Exception as exc:
                self._send_json(503, {
                    "ok": False,
                    "status": "not_ready",
                    "database": "unavailable",
                    "error": f"Database unavailable: {type(exc).__name__}",
                })
                return
            llm_configured = bool(settings.llm_api_key.strip() and settings.llm_model.strip())
            embedding_configured = embeddings_configured()
            self._send_json(200, {
                "ok": True,
                "status": "ready",
                "database": "connected",
                "llm_configured": llm_configured,
                "model": settings.llm_model if llm_configured else None,
                "retrieval": "postgresql_gin_full_text_with_doi_scoping",
                "answer_modes": [
                    "conversation",
                    "deterministic_structured_extraction",
                    "groq_evidence_synthesis" if llm_configured else "retrieval_only_evidence",
                ],
                "retrieval_modes": [
                    "doi_scoped_passage_ranking",
                    "vector_lexical_hybrid" if embedding_configured and corpus.get("vectorized_chunks", 0) else ("lexical_only_until_vectorized" if embedding_configured else "lexical_only"),
                ],
                "embedding_configured": embedding_configured,
                "embedding_model": getattr(settings, "embedding_model", None) if embedding_configured else None,
                "embedding_dimensions": getattr(settings, "embedding_dimension", 384),
                "vectorized_chunks": corpus.get("vectorized_chunks", 0),
                "chunks_missing_embeddings": corpus.get("chunks_missing_embeddings", 0),
                "chunks_needing_embeddings": corpus.get("chunks_needing_embeddings", corpus.get("chunks_missing_embeddings", 0)),
                "rag_ready_documents": corpus.get("rag_ready_documents", 0),
                "indexed_chunks": corpus.get("chunks", 0),
                "documents_waiting_for_index": corpus.get("documents_waiting_for_index", 0),
            })
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        if self.path != "/api/chat":
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > MAX_BODY_BYTES:
                raise ValueError("Request body must be between 1 byte and 64 KB.")
            question, top_k, history = parse_chat_request(self.rfile.read(length))
        except (ValueError, TypeError) as exc:
            self._send_json(400, {"error": str(exc)})
            return

        # The RAG orchestrator decides whether Groq is needed. Deterministic
        # structured extraction and retrieval-only evidence must work without an LLM key.

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def emit(event: dict[str, Any]) -> None:
            data = json.dumps(event, ensure_ascii=False, default=str).encode("utf-8") + b"\n"
            chunk = f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n"
            self.wfile.write(chunk)
            self.wfile.flush()

        streamed = False
        try:
            def on_token(piece: str) -> None:
                nonlocal streamed
                streamed = True
                emit({"type": "token", "text": piece})

            def on_status(message: str) -> None:
                emit({"type": "status", "text": str(message)[:120]})

            result = rag_answer(
                question,
                top_k=top_k,
                history=history,
                on_token=on_token,
                on_status=on_status,
            )
            if not streamed and result.get("answer"):
                emit({"type": "token", "text": result["answer"]})
            emit({"type": "done", "result": result})
        except Exception as exc:
            emit({"type": "error", "message": f"Research request failed: {type(exc).__name__}: {exc}"})
        finally:
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"BULLIONYX research chat: http://{HOST}:{PORT}")
    print("RAG: PostgreSQL GIN retrieval → structured extraction or bounded Groq synthesis")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nResearch chat stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
