from __future__ import annotations
import logging
from pathlib import Path
from typing import Any

from .chunking import semantic_chunks
from .config import get_settings
from .db import docs_for_index, save_chunks, stats, connect, upsert_source, update_rights_review, RIGHTS_STATES
from .embeddings import embed_texts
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
    rows = docs_for_index(limit)
    indexed_docs = 0
    indexed_chunks = 0
    for row in rows:
        text = row.get("index_text") or row.get("extracted_text") or row.get("abstract") or ""
        if not text.strip():
            continue
        chunks = semantic_chunks(text)
        if not chunks:
            continue
        embedding_inputs = [
            "Title: " + row["title"] + "\nSection: " + (chunk.heading or "") + "\n" + chunk.content
            for chunk in chunks
        ]
        vectors = embed_texts(embedding_inputs)
        payload = []
        for chunk, vector in zip(chunks, vectors, strict=True):
            payload.append({
                "index": chunk.index, "heading": chunk.heading, "content": chunk.content,
                "search_text": "Title: " + row["title"] + "\nSection: " + (chunk.heading or "") + "\n" + chunk.content,
                "approx_tokens": chunk.approx_tokens, "embedding": vector,
                "metadata": {"title": row["title"], "canonical_url": row["canonical_url"],
                             "published_at": str(row.get("published_at") or ""),
                             "author": row.get("author") or "", "source_score": row.get("score_total"),
                             "document_type": row.get("document_type") or "",
                             "content_type": row.get("content_type") or "",
                             "evidence_scope": row.get("index_scope") or ("abstract_only" if row.get("content_type") == "metadata_only" else "full_text")},
            })
        indexed_chunks += save_chunks(str(row["id"]), payload)
        indexed_docs += 1
        log.info("Indexed %s (%s chunks)", row["title"][:110], len(payload))
    return {"documents_indexed": indexed_docs, "chunks_indexed": indexed_chunks, "documents_seen": len(rows)}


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
    report["rag_eligibility_note"] = (
        "RAG retrieval requires a non-duplicate record with usable extracted text "
        "or an abstract, indexed into chunks with embeddings."
    )
    json_dump(path, report)
    return report
