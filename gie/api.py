from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, model_validator

from .config import get_settings
from .security import LocalOrTokenAuthMiddleware
from .db import init_db, stats, list_documents
from .embeddings import embeddings_configured
from .rag import answer, retrieve
from .trading.ai_analyst import collect_groq_api_keys
from .trading import dashboard as trading_dashboard

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Gold Intelligence Engine — Research RAG",
    version="0.2.0",
    description="Rights-aware research acquisition, PostgreSQL GIN and DOI-scoped passage retrieval, structured extraction and Groq-grounded XAU/USD research Q&A.",
    lifespan=lifespan,
)
app.add_middleware(
    LocalOrTokenAuthMiddleware,
    token_getter=lambda: {
        "admin": get_settings().api_auth_token,
        "read": get_settings().api_read_token,
    },
    allow_loopback=get_settings().api_auth_allow_loopback,
)


class RetrievalFilters(BaseModel):
    published_after: date | None = None
    published_before: date | None = None
    document_types: list[str] = Field(default_factory=list, max_length=20)
    min_document_score: float | None = Field(default=None, ge=0, le=100)

    @model_validator(mode="after")
    def validate_date_range(self):
        if self.published_after and self.published_before and self.published_after > self.published_before:
            raise ValueError("published_after must not be later than published_before")
        return self

    def to_query_filters(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True, exclude_defaults=True)


class AskRequest(BaseModel):
    question: str = Field(min_length=5, max_length=4000)
    top_k: int = Field(default=8, ge=1, le=30)
    filters: RetrievalFilters = Field(default_factory=RetrievalFilters)
    history: list[dict[str, str]] = Field(default_factory=list, max_length=12)


class SearchRequest(BaseModel):
    query: str = Field(min_length=2, max_length=2000)
    top_k: int = Field(default=8, ge=1, le=30)
    filters: RetrievalFilters = Field(default_factory=RetrievalFilters)


@app.get("/health")
def health():
    try:
        corpus = stats()
        settings = get_settings()
        llm_configured = bool(len(collect_groq_api_keys(settings)) == 1 and settings.llm_model.strip() and settings.llm_provider == "groq")
        return {
            "status": "ok",
            "service": "gie-rag",
            "database": "connected",
            "retrieval": "postgresql_gin_full_text_with_doi_scoping",
            "answer_modes": [
                "conversation",
                "deterministic_structured_extraction",
                "groq_evidence_synthesis" if llm_configured else "retrieval_only_evidence",
            ],
            "retrieval_modes": [
                "doi_scoped_passage_ranking",
                "vector_lexical_hybrid" if embeddings_configured() and corpus.get("vectorized_chunks", 0) else ("lexical_only_until_vectorized" if embeddings_configured() else "lexical_only"),
            ],
            "embedding_configured": embeddings_configured(),
            "embedding_model": getattr(get_settings(), "embedding_model", None) if embeddings_configured() else None,
            "embedding_dimensions": getattr(get_settings(), "embedding_dimension", 384),
            "vectorized_chunks": corpus.get("vectorized_chunks", 0),
            "chunks_missing_embeddings": corpus.get("chunks_missing_embeddings", 0),
            "chunks_needing_embeddings": corpus.get("chunks_needing_embeddings", corpus.get("chunks_missing_embeddings", 0)),
            "llm_configured": llm_configured,
            "llm_provider": settings.llm_provider if llm_configured else None,
            "llm_model": settings.llm_model if llm_configured else None,
            "rag_ready_documents": corpus.get("rag_ready_documents", 0),
            "indexed_chunks": corpus.get("chunks", 0),
            "documents_waiting_for_index": corpus.get("documents_waiting_for_index", 0),
        }
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"RAG health check failed: {exc}") from exc


@app.get("/api/v1/stats")
def get_stats():
    try:
        return stats()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database unavailable: {exc}") from exc


@app.get("/api/v1/documents")
def get_documents(limit: int = 100, status: str | None = None):
    if not 1 <= limit <= 1000:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 1000")
    try:
        return list_documents(limit, status)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database unavailable: {exc}") from exc


@app.post("/api/v1/search")
def search(request: SearchRequest):
    try:
        rows = retrieve(request.query, request.top_k, request.filters.to_query_filters())
        return [{
            "chunk_id": r["id"], "document_id": str(r["document_id"]),
            "chunk_index": r.get("chunk_index"), "match_mode": r.get("match_mode"),
            "title": r["title"], "url": r["canonical_url"], "doi": r.get("doi"),
            "author": r.get("author"), "published_at": r.get("published_at"),
            "publisher_or_source": r.get("source_name"), "heading": r.get("heading"),
            "content": r["content"], "score": float(r.get("combined_score") or 0),
            "section_boost": r.get("section_boost"),
            "vector_rank": r.get("vector_rank"), "text_rank": r.get("text_rank"),
            "document_score": r.get("score_total"),
            "content_type": r.get("content_type"),
            "evidence_scope": r.get("evidence_scope") or ("metadata_only" if r.get("content_type") == "metadata_only" else "full_text"),
            "rights_review": r.get("rights_review"),
        } for r in rows]
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Retrieval failed: {exc}") from exc


@app.post("/api/v1/ask")
def ask(request: AskRequest):
    try:
        return answer(request.question, request.top_k, request.filters.to_query_filters(), request.history[-8:])
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"RAG answer failed: {exc}") from exc


app.mount("/dashboard", trading_dashboard.dashboard_app)
