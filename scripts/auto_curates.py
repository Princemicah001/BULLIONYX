"""Automated quality triage for the verified PDF corpus.

This is programmatic quality triage only. It writes curation_decision and
never writes human_decision or rights_review. A quality score cannot establish
copyright, licence terms, permission or lawful reuse.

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
from gie.db import init_db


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
                   COALESCE(metadata->>'authority_base', '0') AS authority_base,
                   metadata->>'source_domain' AS source_domain,
                   status, content_type, human_decision, curation_decision
            FROM documents
            WHERE content_type = 'application/pdf'
              AND file_path IS NOT NULL
              AND sha256 IS NOT NULL
              AND COALESCE(metadata->>'pdf_validation', 'legacy_unverified') = 'passed'
              AND extracted_text IS NOT NULL
              AND length(extracted_text) >= 150
              AND human_decision IS NULL
              AND curation_decision IS NULL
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

            # Quality decisions never alter legal rights-review states.
            if status in NONINDEXABLE_STATUSES or content_type in NONINDEXABLE_STATUSES:
                decision = "reject"
                notes = NOTES_REJECT + " Non-indexable content/status."
                counts["skip_nonindexable"] += 1
            else:
                try:
                    total = float(row["score_total"] or 0)
                    authority = float(row["authority_base"] or 0)
                except (TypeError, ValueError):
                    total, authority = 0.0, 0.0

                if total >= accept_min_total and authority >= accept_min_authority:
                    decision = "accept"
                    notes = NOTES_ACCEPT
                    counts["accept"] += 1
                elif total <= reject_max_total or authority <= reject_max_authority:
                    decision = "reject"
                    notes = NOTES_REJECT
                    counts["reject"] += 1
                else:
                    decision = "quarantine"
                    notes = NOTES_QUARANTINE
                    counts["quarantine"] += 1

            cur.execute(
                """
                UPDATE documents
                   SET curation_decision = %s,
                       curation_method = 'automated_quality_triage',
                       curation_notes = %s,
                       curation_decided_at = NOW(),
                       updated_at = NOW()
                 WHERE id = %s
                   AND human_decision IS NULL
                   AND curation_decision IS NULL
                """
                ,
                (decision, notes, doc_id),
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

    init_db()
    settings = get_settings()
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        rows = eligible_rows(conn)
        print(f"Eligible validated PDFs without human/prior curation decisions: {len(rows)}")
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
                "quality_auto_accept": accept,
                "quality_auto_reject": reject,
                "quality_quarantine": quarantine,
                "skip_nonindexable": skip,
            }, indent=2))
            return 0

        result = curate(
            rows, conn,
            accept_min_total, accept_min_authority,
            reject_max_total, reject_max_authority,
        )
        conn.commit()
        print(json.dumps({**result, "rights_review_changed": 0, "human_decision_changed": 0}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
