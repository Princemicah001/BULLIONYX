from __future__ import annotations
import logging
from pathlib import Path
from typing import Any

from .chunking import semantic_chunks
from .config import get_settings
from .db import docs_for_index, save_chunks, stats, connect, upsert_source, update_rights_review, RIGHTS_STATES
from .discovery import SourceRegistry
from .utils import json_dump

log = logging.getLogger(__name__)


def register_sources(source_config: Path) -> int:
    registry = SourceRegistry(source_config)
    count = 0
    for source in registry.sources:
        upsert_source({
            "name": source["name"], "base_url": source["base_url"], "domain": source["domain"],
            "category": source.get("category", "general"), "trust_tier": source.get("trust_tier", "C2"),
            "authority_base": float(source.get("authority_base", 55)),
            "access_mode": source.get("access_mode", "seed_only"), "notes": source.get("notes", ""),
        })
        count += 1
    return count


def index_documents(limit: int = 100) -> dict[str, int]:
    """Chunk documents and persist lexical text plus optional dense embeddings."""
    from .embeddings import embed_texts, embeddings_configured

    rows = docs_for_index(limit)
    prepared: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    flat_chunks: list[dict[str, Any]] = []

    for row in rows:
        text = row.get("index_text") or row.get("extracted_text") or row.get("abstract") or ""
        if not text.strip():
            continue
        chunks = semantic_chunks(text)
        if not chunks:
            continue
        payload = []
        for chunk in chunks:
            item = {
                "index": chunk.index, "heading": chunk.heading, "content": chunk.content,
                "search_text": "Title: " + row["title"] + "\nSection: " + (chunk.heading or "") + "\n" + chunk.content,
                "approx_tokens": chunk.approx_tokens,
                "metadata": {"title": row["title"], "canonical_url": row["canonical_url"],
                             "published_at": str(row.get("published_at") or ""),
                             "author": row.get("author") or "", "source_score": row.get("score_total"),
                             "document_type": row.get("document_type") or "",
                             "content_type": row.get("content_type") or "",
                             "evidence_scope": row.get("index_scope") or ("abstract_only" if row.get("content_type") == "metadata_only" else "full_text")},
            }
            payload.append(item)
            flat_chunks.append(item)
        prepared.append((row, payload))

    vectorized_chunks = 0
    if flat_chunks and embeddings_configured():
        vectors = embed_texts([item["search_text"] for item in flat_chunks])
        if len(vectors) != len(flat_chunks):
            raise RuntimeError("Embedding count did not match the number of new chunks.")
        for item, vector in zip(flat_chunks, vectors):
            item["embedding"] = vector
            item["metadata"]["embedding_model"] = get_settings().embedding_model
            item["metadata"]["embedding_dimensions"] = get_settings().embedding_dimension
        vectorized_chunks = len(vectors)

    indexed_docs = 0
    indexed_chunks = 0
    for row, payload in prepared:
        indexed_chunks += save_chunks(str(row["id"]), payload)
        indexed_docs += 1
        log.info("Indexed %s (%s chunks)", row["title"][:110], len(payload))
    return {
        "documents_indexed": indexed_docs,
        "chunks_indexed": indexed_chunks,
        "vectorized_chunks": vectorized_chunks,
        "documents_seen": len(rows),
    }


def vectorize_chunks(batch_size: int = 64, limit: int | None = None) -> dict[str, int]:
    """Create or refresh all vectors with the configured embedding model.

    Progress is checkpoint-safe: each completed batch records its model ID in
    chunk metadata, so rerunning this command resumes at the first missing or
    mismatched vector rather than paying to embed already completed passages.
    """
    from .config import get_settings
    from .db import chunks_for_embedding, update_chunk_embeddings
    from .embeddings import embed_texts, embeddings_configured

    settings = get_settings()
    if not embeddings_configured():
        raise RuntimeError(
            "Set EMBEDDING_API_KEY before vectorizing the corpus. Groq chat credentials "
            "are separate from the text-embedding provider."
        )
    batch_size = max(1, min(int(batch_size), 256))
    totals = {"chunks_vectorized": 0, "batches": 0, "remaining": 0}
    while limit is None or totals["chunks_vectorized"] < int(limit):
        current_batch = batch_size
        if limit is not None:
            current_batch = min(current_batch, max(0, int(limit) - totals["chunks_vectorized"]))
        if current_batch <= 0:
            break
        rows = chunks_for_embedding(settings.embedding_model, settings.embedding_dimension, current_batch)
        if not rows:
            break
        vectors = embed_texts([row["search_text"] for row in rows])
        if len(vectors) != len(rows):
            raise RuntimeError("Embedding count did not match the selected chunk batch.")
        updates = [
            {"id": row["id"], "embedding": vector}
            for row, vector in zip(rows, vectors)
        ]
        written = update_chunk_embeddings(updates, settings.embedding_model)
        totals["chunks_vectorized"] += written
        totals["batches"] += 1
        log.info("Vectorized batch %s: %s chunks", totals["batches"], written)

    remaining = chunks_for_embedding(settings.embedding_model, settings.embedding_dimension, 1)
    totals["remaining"] = 1 if remaining else 0
    return totals


def export_review_csv(path: Path, limit: int = 10000) -> int:
    import csv
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        rows = conn.execute(
            """SELECT title, canonical_url, original_url, author, published_at, doi,
                      score_total, score_band, score_json, metadata, human_decision, human_score, human_notes,
                      status, file_path, text_path, licence_url, open_access, document_type, content_type,
                      curation_decision, curation_method, curation_notes, curation_decided_at
               FROM documents ORDER BY COALESCE(human_score, score_total) DESC NULLS LAST LIMIT %s""", (limit,)
        ).fetchall()
    fields = ["title", "canonical_url", "original_url", "author", "published_at", "doi", "score_total",
              "score_band", "score_confidence", "authority_score", "methodology_score", "relevance_score", "verifiability_score",
              "recency_score", "completeness_score", "recommendation", "human_decision", "human_score",
              "human_notes", "status", "file_path", "text_path", "licence_url", "open_access",
              "document_type", "content_type", "rights_review", "rights_notes", "publisher",
              "source_name", "source_domain", "extraction_type", "extraction_complete",
              "ocr_page_count", "ocr_pages", "ocr_error", "duplicate_of",
              "curation_decision", "curation_method", "curation_notes", "curation_decided_at",
              "rights_evidence_url", "rights_evidence_license_url", "rights_reviewed_by",
              "rights_evidence_candidate_url", "rights_evidence_license_candidate_url"]
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            score = row["score_json"] or {}
            comp = score.get("components", {})
            writer.writerow({
                "title": row["title"], "canonical_url": row["canonical_url"], "original_url": row["original_url"],
                "author": row["author"], "published_at": row["published_at"], "doi": row["doi"],
                "score_total": row["score_total"], "score_band": row["score_band"],
                "score_confidence": (score.get("scoring_confidence") or {}).get("label"),
                "authority_score": comp.get("authority"), "methodology_score": comp.get("methodology"),
                "relevance_score": comp.get("relevance"), "verifiability_score": comp.get("verifiability"),
                "recency_score": comp.get("recency"), "completeness_score": comp.get("completeness"),
                "recommendation": score.get("recommendation"), "human_decision": row["human_decision"],
                "human_score": row["human_score"], "human_notes": row["human_notes"],
                "curation_decision": row["curation_decision"],
                "curation_method": row["curation_method"],
                "curation_notes": row["curation_notes"],
                "curation_decided_at": row["curation_decided_at"],
                "status": row["status"], "file_path": row["file_path"], "text_path": row["text_path"],
                "licence_url": row["licence_url"], "open_access": row["open_access"],
                "document_type": row["document_type"], "content_type": row["content_type"],
                "rights_review": (row["metadata"] or {}).get("rights_review"),
                "rights_notes": (row["metadata"] or {}).get("rights_notes"),
                "rights_evidence_url": (row["metadata"] or {}).get("rights_evidence_url"),
                "rights_evidence_license_url": (row["metadata"] or {}).get("rights_evidence_license_url"),
                "rights_reviewed_by": (row["metadata"] or {}).get("rights_reviewed_by"),
                "rights_evidence_candidate_url": (row["metadata"] or {}).get("rights_evidence_candidate_url"),
                "rights_evidence_license_candidate_url": (row["metadata"] or {}).get("rights_evidence_license_candidate_url"),
                "publisher": (row["metadata"] or {}).get("publisher"),
                "source_name": (row["metadata"] or {}).get("source_name"),
                "source_domain": (row["metadata"] or {}).get("source_domain"),
                "extraction_type": ((row["metadata"] or {}).get("extraction") or {}).get("method")
                    or (row["metadata"] or {}).get("extraction_type"),
                "extraction_complete": ((row["metadata"] or {}).get("extraction") or {}).get("complete"),
                "ocr_page_count": ((row["metadata"] or {}).get("extraction") or {}).get("ocr_page_count"),
                "ocr_pages": ",".join(map(str, ((row["metadata"] or {}).get("extraction") or {}).get("ocr_pages") or [])),
                "ocr_error": ((row["metadata"] or {}).get("extraction") or {}).get("ocr_error")
                    or (row["metadata"] or {}).get("extraction_error"),
                "duplicate_of": (row["metadata"] or {}).get("duplicate_of"),
            })
    return len(rows)


def import_review_csv(path: Path) -> dict[str, int]:
    import csv
    from .db import update_human_review
    updated, missing, invalid = 0, 0, 0
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            url = (row.get("canonical_url") or row.get("original_url") or "").strip()
            if not url:
                invalid += 1
                continue
            decision = (row.get("human_decision") or "").strip().lower() or None
            score_raw = (row.get("human_score") or "").strip()
            try:
                score = float(score_raw) if score_raw else None
                if score is not None and not 0 <= score <= 100:
                    raise ValueError("human_score must be between 0 and 100")
                notes = (row.get("human_notes") or "").strip() or None
                rights_value = (row.get("rights_review") or "").strip().lower()
                if rights_value and rights_value not in RIGHTS_STATES:
                    invalid += 1
                    continue
                found = False
                if decision is not None or score is not None or notes is not None:
                    found = update_human_review(url, decision, score, notes)
                if rights_value:
                    rights_notes = (row.get("rights_notes") or "").strip() or None
                    rights_evidence_url = (row.get("rights_evidence_url") or "").strip() or None
                    rights_evidence_license_url = (row.get("rights_evidence_license_url") or "").strip() or None
                    rights_reviewed_by = (row.get("rights_reviewed_by") or "").strip() or None
                    found = update_rights_review(
                        url,
                        rights_value,
                        rights_notes,
                        rights_evidence_url,
                        rights_evidence_license_url,
                        rights_reviewed_by,
                    ) or found
                if found:
                    updated += 1
                else:
                    missing += 1
            except (ValueError, TypeError):
                invalid += 1
    return {"updated": updated, "missing_urls": missing, "invalid_rows": invalid}


def write_report(path: Path) -> dict[str, Any]:
    report = stats()
    report["quality_note"] = "Scoring is a heuristic triage aid; document authority and relevance require human review."
    report["provenance_note"] = (
        "Source, quality and rights-review fields are retained for traceability; "
        "they do not block private technical retrieval from locally stored corpus data."
    )
    from .embeddings import embeddings_configured

    report["rag_eligibility_note"] = (
        "BULLIONYX routes each message through an LLM conversation/research classifier. "
        "Research queries use DOI-scoped retrieval or pgvector plus PostgreSQL GIN lexical fusion "
        "when a configured embedding provider has populated the corpus; otherwise GIN lexical "
        "retrieval remains the fallback. Retrieved evidence is passed to Groq for synthesis."
    )
    report["vector_readiness"] = {
        "embedding_provider_configured": embeddings_configured(),
        "vectorized_chunks": report.get("vectorized_chunks", 0),
        "chunks_missing_embeddings": report.get("chunks_missing_embeddings", 0),
    }
    json_dump(path, report)
    return report
