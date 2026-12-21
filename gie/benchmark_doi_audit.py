#!/usr/bin/env python3
"""Read-only diagnostic for DOI-labelled RAG benchmark coverage.

Shows whether each expected benchmark paper is absent from the database,
present but not indexed, indexed but excluded from retrieval, or eligible.
It does not change documents, rights flags, chunks, or embeddings.

Run:
    python -m gie.benchmark_doi_audit
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from gie.db import connect
from gie.evaluation import normalize_doi

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = PROJECT_ROOT / "data" / "evaluation" / "xauusd_rag_eval.jsonl"
DEFAULT_OUTPUT = Path("data/reports/benchmark_doi_audit.json")


def load_expected_dois(dataset: Path) -> dict[str, list[str]]:
    topics: dict[str, list[str]] = defaultdict(list)
    with dataset.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSONL at line {line_no}: {exc}") from exc
            if not item.get("question") or not item.get("expected_dois"):
                raise ValueError(
                    f"Line {line_no} requires question and non-empty expected_dois"
                )
            topic = str(item.get("topic") or f"line_{line_no}")
            for raw_doi in item["expected_dois"]:
                doi = normalize_doi(raw_doi)
                if not doi:
                    raise ValueError(
                        f"Line {line_no} contains an invalid DOI: {raw_doi!r}"
                    )
                if topic not in topics[doi]:
                    topics[doi].append(topic)
    if not topics:
        raise ValueError("Evaluation dataset is empty")
    return dict(topics)


def classify_records(records: list[dict[str, Any]]) -> str:
    if not records:
        return "not_in_database"
    if any(
        row.get("status") == "indexed" and int(row.get("research_chunk_count") or 0) > 0
        for row in records
    ):
        return "retrieval_eligible"
    if any(
        row.get("status") == "indexed" and int(row.get("chunk_count") or 0) > 0
        for row in records
    ):
        return "metadata_only_lead"
    if any(row.get("status") == "indexed" for row in records):
        return "indexed_but_excluded"
    return "present_but_not_indexed"


def collect_diagnostic(dataset: Path = DEFAULT_DATASET) -> dict[str, Any]:
    expected = load_expected_dois(dataset)
    by_doi: dict[str, list[dict[str, Any]]] = defaultdict(list)

    with connect() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        rows = conn.execute(
            """SELECT
                   d.doi,
                   d.title,
                   d.canonical_url,
                   d.status,
                   d.human_decision,
                   d.curation_decision,
                   COALESCE(d.metadata->>'rights_review', 'missing') AS rights_review,
                   d.metadata->>'rights_evidence_url' AS rights_evidence_url,
                   COALESCE(d.content_type, 'unknown') AS content_type,
                   COALESCE(d.metadata->>'source_domain', s.domain, 'unknown') AS source_domain,
                   COALESCE(d.score_band, 'unscored') AS score_band,
                   (COALESCE(length(btrim(d.extracted_text)), 0) >= 150
                    OR COALESCE(length(btrim(d.abstract)), 0) >= 150) AS has_usable_text,
                   (SELECT COUNT(*) FROM chunks c WHERE c.document_id=d.id) AS chunk_count,
                   (SELECT COUNT(*) FROM chunks c
                     WHERE c.document_id=d.id
                       AND COALESCE(c.metadata->>'evidence_scope', 'full_text')
                           IN ('full_text','abstract_only')) AS research_chunk_count
              FROM documents d
              LEFT JOIN sources s ON s.id=d.source_id
             WHERE d.doi IS NOT NULL AND btrim(d.doi) <> ''
             ORDER BY d.doi, d.updated_at DESC"""
        ).fetchall()

    for row in rows:
        doi = normalize_doi(row.get("doi"))
        if doi in expected:
            by_doi[doi].append({
                "title": row.get("title"),
                "canonical_url": row.get("canonical_url"),
                "status": row.get("status"),
                "human_decision": row.get("human_decision") or "missing",
                "curation_decision": row.get("curation_decision") or "missing",
                "rights_review": row.get("rights_review") or "missing",
                "rights_evidence_url": row.get("rights_evidence_url"),
                "content_type": row.get("content_type"),
                "source_domain": row.get("source_domain"),
                "score_band": row.get("score_band"),
                "has_usable_text": bool(row.get("has_usable_text")),
                "chunk_count": int(row.get("chunk_count") or 0),
                "research_chunk_count": int(row.get("research_chunk_count") or 0),
            })

    reports = []
    counts: Counter[str] = Counter()
    for doi, topics in sorted(expected.items()):
        records = by_doi.get(doi, [])
        state = classify_records(records)
        counts[state] += 1
        reports.append({
            "doi": doi,
            "topics": topics,
            "state": state,
            "database_records": len(records),
            "records": records,
        })

    return {
        "dataset": str(dataset),
        "unique_expected_dois": len(expected),
        "database_records_with_any_expected_doi": sum(
            len(records) for records in by_doi.values()
        ),
        "coverage_by_state": {
            state: counts.get(state, 0)
            for state in (
                "retrieval_eligible",
                "metadata_only_lead",
                "indexed_but_excluded",
                "present_but_not_indexed",
                "not_in_database",
            )
        },
        "expected_dois": reports,
        "read_only": True,
        "interpretation": (
            "not_in_database means no document record carries that DOI; "
            "present_but_not_indexed means a matching record exists but is not "
            "indexed; indexed_but_excluded means it is indexed but fails the "
            "retrieval eligibility filter; retrieval_eligible means at least one "
            "matching record can be retrieved. Database rights flags are workflow "
            "states and do not independently establish legal reuse permission."
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Diagnose benchmark DOI coverage across all corpus records (read-only)"
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    report = collect_diagnostic(args.dataset)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    print(f"\nSaved read-only DOI audit to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
