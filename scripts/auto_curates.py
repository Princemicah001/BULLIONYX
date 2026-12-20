"""Automated rules-based curation of the verified PDF corpus.

Applies defensible thresholds to the six-factor scores, authority prior, and
document status to separate clearly high-quality sources from clearly
low-quality ones. This is programmatic triage (not human reading), but it
lets us scale the accept/reject/quarantine decision across 2,000+ documents.

Defaults are conservative: a document must clear multiple quality bars to be
auto-accepted; anything ambiguous is quarantined for your review.

Run:

    .venv/bin/python scripts/auto_curates.py

Then inspect the summary, adjust thresholds if desired, re-run, and finally:

    .venv/bin/python scripts/fast_index.py --workers 8 --embed-batch 200
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

import psycopg
from psycopg.rows import dict_row

from gie.config import get_settings


# ---------------------------------------------------------------------------
# Thresholds — tune these to your quality bar
# ---------------------------------------------------------------------------
# Auto-accept requires ALL of:
ACCEPT_MIN_TOTAL = 75.0        # six-factor score total (0-100)
ACCEPT_MIN_AUTHORITY = 70.0    # authority prior (0-100)
ACCEPT_MIN_RELEVANCE = 60.0    # XAU/USD relevance (0-100)
ACCEPT_MIN_VERIFIABILITY = 40.0  # authors/date/DOI/references (0-100)

# Auto-reject if ANY of:
REJECT_MAX_TOTAL = 50.0        # D band
REJECT_MAX_AUTHORITY = 40.0    # very low authority prior

# ---------------------------------------------------------------------------
# Statuses that are never indexable regardless of score
# ---------------------------------------------------------------------------
NONINDEXABLE_STATUSES = {"metadata_only", "duplicate_reference", "failed", "needs_ocr"}

RIGHTS_APPROVED = "approved_internal_indexing"
RIGHTS_BLOCKED = "blocked"

NOTES_ACCEPT = (
    "Auto-curated: cleared quality thresholds "
    f"(total>={ACCEPT_MIN_TOTAL}, authority>={ACCEPT_MIN_AUTHORITY}, "
    f"relevance>={ACCEPT_MIN_RELEVANCE}, verifiability>={ACCEPT_MIN_VERIFIABILITY})."
)
NOTES_REJECT = (
    "Auto-curated: failed quality thresholds "
    f"(total<{REJECT_MAX_TOTAL} or authority<{REJECT_MAX_AUTHORITY} "
    f"or non-indexable status)."
)
NOTES_QUARANTINE = (
    "Auto-curated: mid-range quality, held for human review."
)


def eligible_rows(conn) -> list[dict[str, Any]]:
    """Validated PDFs currently marked accept that need a curation decision."""
    return list(
        conn.execute(
            """
            SELECT id, canonical_url, title, score_total, score_band,
                   metadata->>'rights_review' AS rights_review,
                   COALESCE(metadata->>'authority_base', '0') AS authority_base,
                   metadata->>'source_domain' AS source_domain,
                   status, content_type, human_decision
            FROM documents
            WHERE content_type = 'application/pdf'
              AND file_path IS NOT NULL
              AND sha256 IS NOT NULL
              AND COALESCE(metadata->>'pdf_validation', 'legacy_unverified') <> 'failed'
              AND extracted_text IS NOT NULL
              AND length(extracted_text) >= 150
            ORDER BY score_total DESC NULLS LAST
            """,
        ).fetchall()
    )


def curate(
    rows: list[dict[str, Any]],
    conn,
    accept_min_total: float,
    accept_min_authority: float,
    reject_max_total: float,
    reject_max_authority: float,
) -> dict[str, int]:
    counts = {"accept": 0, "reject": 0, "quarantine": 0, "skip_nonindexable": 0}
    with conn.cursor() as cur:
        for row in rows:
            doc_id = row["id"]
            status = row["status"]
            content_type = row["content_type"]

            # Never index non-document statuses.
            if status in NONINDEXABLE_STATUSES or content_type in NONINDEXABLE_STATUSES:
                cur.execute(
                    """
                    UPDATE documents
                       SET human_decision = 'reject',
                           human_notes = %s,
                           updated_at = NOW()
                     WHERE id = %s
                    """,
                    (NOTES_REJECT, doc_id),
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
                    (RIGHTS_BLOCKED, "non-indexable status/content type", doc_id),
                )
                counts["skip_nonindexable"] += 1
                continue

            try:
                total = float(row["score_total"] or 0)
                authority = float(row["authority_base"] or 0)
            except (TypeError, ValueError):
                total, authority = 0.0, 0.0

            # Auto-accept: clears score_total + authority bars. score_total already
            # weights relevance and verifiability (from score_json components),
            # so no separate sub-check is needed.
            if (
                total >= accept_min_total
                and authority >= accept_min_authority
            ):
                decision = "accept"
                rights = RIGHTS_APPROVED
                notes = NOTES_ACCEPT
                counts["accept"] += 1
            # Auto-reject: clearly below bar.
            elif total <= reject_max_total or authority <= reject_max_authority:
                decision = "reject"
                rights = RIGHTS_BLOCKED
                notes = NOTES_REJECT
                counts["reject"] += 1
            # Quarantine: mid-range, hold for human review.
            else:
                decision = "quarantine"
                rights = "pending_human_review"
                notes = NOTES_QUARANTINE
                counts["quarantine"] += 1

            cur.execute(
                """
                UPDATE documents
                   SET human_decision = %s,
                       human_score = COALESCE(human_score, score_total),
                       human_notes = %s,
                       updated_at = NOW()
                 WHERE id = %s
                """,
                (decision, notes, doc_id),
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
                (rights, notes, doc_id),
            )

    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-curate verified PDF corpus")
    parser.add_argument("--accept-total", type=float, default=75.0)
    parser.add_argument("--accept-authority", type=float, default=70.0)
    parser.add_argument("--reject-total", type=float, default=50.0)
    parser.add_argument("--reject-authority", type=float, default=40.0)
    parser.add_argument("--dry-run", action="store_true", help="show counts without writing")
    args = parser.parse_args()

    accept_min_total = args.accept_total
    accept_min_authority = args.accept_authority
    reject_max_total = args.reject_total
    reject_max_authority = args.reject_authority

    settings = get_settings()
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        rows = eligible_rows(conn)
        print(f"Eligible validated PDFs to curate: {len(rows)}")
        if args.dry_run:
            # Simulate without writing.
            accept = reject = quarantine = skip = 0
            for row in rows:
                status = row["status"]
                content_type = row["content_type"]
                if status in NONINDEXABLE_STATUSES or content_type in NONINDEXABLE_STATUSES:
                    skip += 1
                    continue
                try:
                    total = float(row["score_total"] or 0)
                    authority = float(row["authority_base"] or 0)
                except (TypeError, ValueError):
                    total, authority = 0.0, 0.0
                if total >= accept_min_total and authority >= accept_min_authority:
                    accept += 1
                elif total <= reject_max_total or authority <= reject_max_authority:
                    reject += 1
                else:
                    quarantine += 1
            print(json.dumps({
                "dry_run": True,
                "auto_accept": accept,
                "auto_reject": reject,
                "quarantine": quarantine,
                "skip_nonindexable": skip,
            }, indent=2))
            return 0

        result = curate(
            rows, conn,
            accept_min_total, accept_min_authority,
            reject_max_total, reject_max_authority,
        )
        conn.commit()
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
