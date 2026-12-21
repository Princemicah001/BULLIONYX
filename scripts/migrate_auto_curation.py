#!/usr/bin/env python3
"""Safely migrate legacy automated curation decisions out of human/rights fields.

Default mode is a dry run. --apply moves decisions written by the former
auto_curates.py into curation_decision, clears the misleading human_decision,
and resets rights flags that were written by the old quality-only workflow.

Chunks and source files are never deleted. Documents whose rights state is
reset remain stored but are excluded from indexing/retrieval until an evidenced
rights review is completed.
"""
from __future__ import annotations

import argparse
import json

from gie.db import connect, init_db


LEGACY_MARKER = "Auto-curated:%"


def preview(conn) -> dict:
    rows = conn.execute(
        """SELECT
               COALESCE(metadata->>'rights_review', 'missing') AS rights_review,
               status,
               COUNT(*) AS documents,
               COUNT(*) FILTER (WHERE human_decision IS NOT NULL) AS with_legacy_decision,
               COUNT(*) FILTER (WHERE status='indexed') AS indexed_documents
          FROM documents
         WHERE human_notes LIKE %s
            OR metadata->>'rights_notes' LIKE %s
         GROUP BY 1, 2
         ORDER BY documents DESC""",
        (LEGACY_MARKER, LEGACY_MARKER),
    ).fetchall()
    return {
        "dry_run": True,
        "legacy_auto_curated_documents": sum(int(row["documents"]) for row in rows),
        "groups": [dict(row) for row in rows],
        "will_preserve_chunks": True,
        "will_reset_legacy_auto_rights_flags": True,
    }


def apply_migration(conn) -> dict:
    row = conn.execute(
        """WITH migrated AS (
               UPDATE documents
                  SET curation_decision = COALESCE(
                          curation_decision,
                          CASE WHEN human_notes LIKE %s THEN human_decision END
                      ),
                      curation_method = COALESCE(curation_method, 'legacy_auto_curates'),
                      curation_notes = COALESCE(
                          curation_notes,
                          CASE WHEN human_notes LIKE %s THEN human_notes END
                      ),
                      curation_decided_at = COALESCE(curation_decided_at, updated_at),
                      human_decision = CASE
                          WHEN human_notes LIKE %s THEN NULL
                          ELSE human_decision
                      END,
                      human_notes = CASE
                          WHEN human_notes LIKE %s THEN NULL
                          ELSE human_notes
                      END,
                      metadata = CASE
                          WHEN metadata->>'rights_notes' LIKE %s THEN
                              (metadata - 'rights_notes') || jsonb_build_object(
                                  'rights_previous_state', COALESCE(metadata->>'rights_review', 'missing'),
                                  'rights_previous_notes', metadata->>'rights_notes',
                                  'rights_review', 'pending_human_review',
                                  'rights_remediation_at', NOW()::text,
                                  'rights_remediation_reason',
                                  'Legacy auto-curation set rights state from quality score only'
                              )
                          ELSE metadata
                      END,
                      updated_at = NOW()
                WHERE human_notes LIKE %s
                   OR metadata->>'rights_notes' LIKE %s
                RETURNING id
           )
           SELECT COUNT(*) AS migrated_documents FROM migrated""",
        (
            LEGACY_MARKER, LEGACY_MARKER, LEGACY_MARKER, LEGACY_MARKER,
            LEGACY_MARKER, LEGACY_MARKER, LEGACY_MARKER,
        ),
    ).fetchone()
    conn.commit()
    return {
        "dry_run": False,
        "migrated_documents": int(row["migrated_documents"]),
        "chunks_deleted": 0,
        "source_files_deleted": 0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Migrate old automated quality decisions away from human and rights fields"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="apply the migration; without this flag the script only previews changes",
    )
    args = parser.parse_args()

    # Additive schema migration: creates curation columns if this database has
    # not yet run the new application schema.
    init_db()
    with connect() as conn:
        if args.apply:
            result = apply_migration(conn)
        else:
            conn.execute("SET TRANSACTION READ ONLY")
            result = preview(conn)
    print(json.dumps(result, indent=2, default=str))
    if not args.apply:
        print("\nNo records were changed. Re-run with --apply after reviewing the preview.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
