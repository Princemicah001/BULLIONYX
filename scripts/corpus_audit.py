#!/usr/bin/env python3
"""Read-only audit of BULLIONYX document quality and retrieval readiness.

Run:
    python scripts/corpus_audit.py
    python scripts/corpus_audit.py --out data/reports/corpus_audit.json

This script never changes document, chunk, rights or index state.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from gie.db import connect


def collect_audit() -> dict[str, Any]:
    with connect() as conn:
        # Enforce read-only mode at PostgreSQL level.
        conn.execute("SET TRANSACTION READ ONLY")

        summary = conn.execute(
            """SELECT
                (SELECT COUNT(*) FROM documents) AS documents_total,
                (SELECT COUNT(*) FROM documents
                  WHERE content_type='application/pdf') AS pdf_records,
                (SELECT COUNT(*) FROM documents
                  WHERE content_type='application/pdf'
                    AND file_path IS NOT NULL AND sha256 IS NOT NULL
                    AND status <> 'duplicate'
                ) AS pdf_files_with_checksum,
                (SELECT COUNT(*) FROM documents
                  WHERE content_type='application/pdf'
                    AND metadata->>'pdf_validation'='passed'
                ) AS pdfs_validation_passed,
                (SELECT COUNT(*) FROM documents
                  WHERE content_type='application/pdf'
                    AND metadata->>'pdf_validation'='failed'
                ) AS pdfs_validation_failed,
                (SELECT COUNT(*) FROM documents
                  WHERE content_type='application/pdf'
                    AND (metadata->>'pdf_validation' IS NULL
                         OR metadata->>'pdf_validation'='legacy_unverified')
                ) AS pdfs_legacy_unverified,
                (SELECT COUNT(*) FROM documents
                  WHERE extracted_text IS NOT NULL
                    AND length(btrim(extracted_text)) >= 150
                ) AS usable_extracted_text,
                (SELECT COUNT(*) FROM documents
                  WHERE (extracted_text IS NULL OR length(btrim(extracted_text)) < 150)
                    AND abstract IS NOT NULL AND length(btrim(abstract)) >= 150
                ) AS usable_abstract_only,
                (SELECT COUNT(*) FROM documents d
                  WHERE d.status <> 'duplicate'
                    AND COALESCE(d.content_type, '') <> 'duplicate_reference'
                    AND NULLIF(BTRIM(d.canonical_url), '') IS NOT NULL
                ) AS documents_in_index_catalogue,
                (SELECT COUNT(*) FROM documents
                  WHERE extracted_text IS NOT NULL
                    AND length(btrim(extracted_text)) < 150
                ) AS short_extracted_text,
                (SELECT COUNT(*) FROM documents
                  WHERE content_type='application/pdf'
                    AND extracted_text IS NULL
                ) AS pdf_without_extracted_text,
                (SELECT COUNT(*) FROM documents
                  WHERE doi IS NOT NULL AND btrim(doi) <> '') AS documents_with_doi,
                (SELECT COUNT(*) FROM documents
                  WHERE doi IS NULL OR btrim(doi) = '') AS documents_without_doi,
                (SELECT COUNT(*) FROM documents
                  WHERE status='indexed') AS indexed_documents,
                (SELECT COUNT(*) FROM documents d
                  WHERE d.status='indexed'
                    AND EXISTS (SELECT 1 FROM chunks c WHERE c.document_id=d.id)
                ) AS retrieval_eligible_documents,
                (SELECT COUNT(*) FROM documents d
                  WHERE d.status <> 'duplicate'
                    AND COALESCE(d.content_type, '') <> 'duplicate_reference'
                    AND NULLIF(BTRIM(d.canonical_url), '') IS NOT NULL
                    AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.document_id=d.id)
                ) AS indexable_documents_not_yet_indexed,
                (SELECT COUNT(*) FROM documents d
                  WHERE d.status='indexed'
                    AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.document_id=d.id)
                ) AS indexed_documents_without_chunks,
                (SELECT COUNT(*) FROM chunks) AS chunks_total,
                (SELECT COUNT(*) FROM chunks WHERE embedding IS NOT NULL) AS chunks_with_embeddings,
                (SELECT COUNT(*) FROM chunks WHERE embedding IS NULL) AS chunks_without_embeddings,
                (SELECT COUNT(*) FROM chunks WHERE search_text IS NOT NULL AND btrim(search_text) <> '') AS chunks_with_search_text,
                (SELECT COUNT(*) FROM chunks WHERE search_text IS NULL OR btrim(search_text) = '') AS chunks_without_search_text,
                (SELECT COUNT(DISTINCT document_id) FROM chunks) AS documents_with_chunks,
                (SELECT ROUND(AVG(chunk_count)::numeric, 2)
                   FROM (SELECT COUNT(*) AS chunk_count FROM chunks GROUP BY document_id) q
                ) AS avg_chunks_per_document,
                (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY chunk_count)
                   FROM (SELECT COUNT(*) AS chunk_count FROM chunks GROUP BY document_id) q
                ) AS median_chunks_per_document,
                (SELECT MAX(chunk_count)
                   FROM (SELECT COUNT(*) AS chunk_count FROM chunks GROUP BY document_id) q
                ) AS max_chunks_per_document,
                (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY length(extracted_text))
                   FROM documents
                  WHERE extracted_text IS NOT NULL AND length(btrim(extracted_text)) >= 150
                ) AS median_extracted_characters,
                (SELECT percentile_cont(0.9) WITHIN GROUP (ORDER BY length(extracted_text))
                   FROM documents
                  WHERE extracted_text IS NOT NULL AND length(btrim(extracted_text)) >= 150
                ) AS p90_extracted_characters
            """,
        ).fetchone()

        def grouped(sql: str) -> list[dict[str, Any]]:
            return [dict(row) for row in conn.execute(sql).fetchall()]

        statuses = grouped(
            """SELECT status, COUNT(*) AS documents
                 FROM documents GROUP BY status
                ORDER BY documents DESC, status"""
        )
        content_types = grouped(
            """SELECT COALESCE(content_type, 'unknown') AS content_type,
                      COUNT(*) AS documents
                 FROM documents GROUP BY 1
                ORDER BY documents DESC"""
        )
        score_bands = grouped(
            """SELECT COALESCE(score_band, 'unscored') AS score_band,
                      COUNT(*) AS documents,
                      ROUND(AVG(score_total)::numeric, 1) AS avg_score
                 FROM documents
                GROUP BY 1
                ORDER BY documents DESC"""
        )
        rights_states = grouped(
            """SELECT COALESCE(metadata->>'rights_review', 'missing') AS rights_review,
                      COUNT(*) AS documents
                 FROM documents
                GROUP BY 1
                ORDER BY documents DESC"""
        )
        rights_evidence = grouped(
            """SELECT
                   CASE
                     WHEN metadata->>'rights_review' IN
                          ('approved_internal_indexing','public_domain','open_license_verified','permission_granted')
                       AND left(metadata->>'rights_evidence_url', 8) = 'https://'
                       THEN 'cleared_with_evidence'
                     WHEN metadata->>'rights_review' IN
                          ('approved_internal_indexing','public_domain','open_license_verified','permission_granted')
                       THEN 'cleared_flag_missing_evidence'
                     ELSE 'not_cleared'
                   END AS evidence_state,
                   COUNT(*) AS documents
                 FROM documents
                GROUP BY 1
                ORDER BY documents DESC"""
        )
        extraction_methods = grouped(
            """SELECT COALESCE(
                       metadata #>> '{extraction,method}',
                       metadata->>'extraction_type',
                       'unknown'
                   ) AS extraction_method,
                   COUNT(*) AS documents,
                   COUNT(*) FILTER (
                       WHERE metadata #>> '{extraction,complete}' = 'true'
                   ) AS explicitly_complete,
                   COUNT(*) FILTER (
                       WHERE metadata #>> '{extraction,complete}' = 'false'
                   ) AS explicitly_incomplete,
                   COUNT(*) FILTER (
                       WHERE metadata #>> '{extraction,complete}' IS NULL
                   ) AS completeness_not_recorded
                 FROM documents
                WHERE extracted_text IS NOT NULL
                GROUP BY 1
                ORDER BY documents DESC"""
        )
        source_domains = grouped(
            """SELECT COALESCE(metadata->>'source_domain', 'unknown') AS source_domain,
                      COUNT(*) AS documents,
                      ROUND(AVG(score_total)::numeric, 1) AS avg_score,
                      COUNT(*) FILTER (
                          WHERE extracted_text IS NOT NULL
                            AND length(btrim(extracted_text)) >= 150
                      ) AS with_usable_text,
                      COUNT(*) FILTER (WHERE doi IS NOT NULL AND btrim(doi) <> '') AS with_doi
                 FROM documents
                GROUP BY 1
                ORDER BY documents DESC
                LIMIT 30"""
        )

    report = {
        "summary": dict(summary),
        "status_distribution": statuses,
        "content_type_distribution": content_types,
        "score_band_distribution": score_bands,
        "rights_review_distribution": rights_states,
        "rights_evidence_distribution": rights_evidence,
        "extraction_method_distribution": extraction_methods,
        "top_source_domains": source_domains,
        "retrieval_policy": {
            "eligible_documents_require": [
                "non-duplicate record",
                "a canonical source URL (a missing title falls back to that URL)",
                "indexed passage text with a populated search_text field",
            ],
            "review_and_rights_fields": (
                "Human and rights-review fields are retained as provenance metadata. "
                "They do not block private technical retrieval in this corpus."
            ),
        },
        "retrieval_engine": {
            "mode": "postgresql_full_text",
            "index": "GIN on to_tsvector(english, chunks.search_text)",
            "semantic_vector_search": "disabled; existing vector values are retained as legacy data",
            "new_indexing": "writes searchable text passages without downloading an embedding model",
            "groq": "cloud LLM synthesis only; Groq embeddings are not available for this project/account",
        },
        "read_only": True,
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audit BULLIONYX document quality and retrieval readiness (read-only)"
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("data/reports/corpus_audit.json"),
        help="output JSON report path",
    )
    args = parser.parse_args()

    report = collect_audit()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(report, indent=2, default=str) + "\\n",
        encoding="utf-8",
    )
    print(json.dumps(report, indent=2, default=str))
    print(f"\\nSaved read-only audit to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
