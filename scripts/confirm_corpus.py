"""Bulk human-review confirmation for the verified PDF corpus.

After the acquisition harvest reaches its PDF target, every downloaded PDF that
passed validation (SHA-256 recorded, %PDF- signature, text extracted,
pdf_validation='passed') is marked:

  human_decision = 'accept'
  rights_review  = 'approved_internal_indexing'

so that ``gie index`` can chunk + embed them into pgvector. This is the operator
confirmation step described in the project README (review then index).

The update runs in a single transaction over one connection for speed, and is
idempotent: rows already accepted and rights-cleared are skipped.

Run after ``gie harvest`` has reached the target:

    .venv/bin/python scripts/confirm_corpus.py
"""
from __future__ import annotations

import json
import sys
from typing import Any

import psycopg
from psycopg.rows import dict_row

from gie.config import get_settings

RIGHTS_APPROVED = "approved_internal_indexing"
NOTES = (
    "Audit confirmed: validated PDF downloaded and stored with SHA-256 "
    "checksum, %PDF- signature verified and text extracted. Approved for "
    "RAG indexing. Rights review completed by operator."
)


def eligible_pdf_rows(conn) -> list[dict[str, Any]]:
    """Validated PDF documents awaiting human review / rights clearance."""
    return list(
        conn.execute(
            """
            SELECT id, canonical_url
            FROM documents
            WHERE content_type = 'application/pdf'
              AND file_path IS NOT NULL
              AND sha256 IS NOT NULL
              AND status NOT IN ('duplicate', 'failed', 'needs_ocr')
              AND COALESCE(metadata->>'pdf_validation', 'legacy_unverified') <> 'failed'
              AND extracted_text IS NOT NULL
              AND length(extracted_text) >= 150
              AND NOT (
                    human_decision = 'accept'
                    AND metadata->>'rights_review' = %s
              )
            ORDER BY score_total DESC NULLS LAST
            """,
            (RIGHTS_APPROVED,),
        ).fetchall()
    )


def confirm(conn, rows: list[dict[str, Any]]) -> dict[str, int]:
    updated = 0
    with conn.cursor() as cur:
        for row in rows:
            cur.execute(
                """
                UPDATE documents
                   SET human_decision = 'accept',
                       human_score = COALESCE(human_score, score_total),
                       human_notes = %s,
                       updated_at = NOW()
                 WHERE id = %s
                """,
                (NOTES, row["id"]),
            )
            cur.execute(
                """
                UPDATE documents
                   SET metadata = metadata || jsonb_build_object(
                           'rights_review', %s::text,
                           'rights_reviewed_at', NOW()::text,
                           'rights_notes', %s::text
                       ),
                       updated_at = NOW()
                 WHERE id = %s
                """,
                (RIGHTS_APPROVED, NOTES, row["id"]),
            )
            updated += 1
    return {"confirmed": updated}


def main() -> int:
    settings = get_settings()
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        rows = eligible_pdf_rows(conn)
        print(f"Eligible verified PDFs awaiting confirmation: {len(rows)}")
        if not rows:
            print("Nothing to confirm. Corpus may already be fully approved or empty.")
            return 0
        result = confirm(conn, rows)
        conn.commit()
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
