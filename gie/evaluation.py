from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from .db import connect
from .rag import retrieve


def normalize_doi(value: str | None) -> str:
    if not value:
        return ""
    doi = str(value).strip().lower()
    doi = re.sub(r"^doi:\s*", "", doi)
    doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi)
    doi = doi.rstrip(" .;/")
    # DOI registrants use 4–9 digits after the 10. prefix; reject titles,
    # URLs and other accidental labels rather than treating them as DOIs.
    return doi if re.fullmatch(r"10\.\d{4,9}/\S+", doi) else ""


def _indexed_corpus_dois() -> set[str]:
    """Return DOI labels with full-text or abstract chunks available to retrieval."""
    with connect() as conn:
        rows = conn.execute(
            """SELECT DISTINCT d.doi
                 FROM documents d
                WHERE d.doi IS NOT NULL
                  AND btrim(d.doi) <> ''
                  AND d.status='indexed'
                  AND EXISTS (
                      SELECT 1 FROM chunks c
                       WHERE c.document_id=d.id
                         AND COALESCE(c.metadata->>'evidence_scope', 'full_text')
                             IN ('full_text','abstract_only')
                  )"""
        ).fetchall()
    return {
        normalize_doi(row.get("doi"))
        for row in rows
        if normalize_doi(row.get("doi"))
    }

def _ranked_document_dois(question: str, top_k: int) -> tuple[list[str], list[str]]:
    """Retrieve a wider chunk pool, then rank unique documents for document metrics."""
    pool_size = min(50, max(top_k, top_k * 4))
    rows = retrieve(question, top_k=pool_size)
    ranked_dois: list[str] = []
    ranked_titles: list[str] = []
    seen_documents: set[str] = set()
    seen_dois: set[str] = set()

    for row in rows:
        document_id = str(row.get("document_id") or row.get("id") or "")
        if document_id and document_id in seen_documents:
            continue
        if document_id:
            seen_documents.add(document_id)

        scope = row.get("evidence_scope") or (
            "abstract_only" if row.get("content_type") == "metadata_only" else "full_text"
        )
        if scope == "metadata_only":
            continue

        doi = normalize_doi(row.get("doi"))
        # Different repository copies of the same DOI count as one relevant paper.
        if doi and doi in seen_dois:
            continue
        if doi:
            seen_dois.add(doi)

        ranked_dois.append(doi)
        ranked_titles.append(str(row.get("title") or ""))

        if len(ranked_dois) >= top_k:
            break

    return ranked_dois, ranked_titles


def _case_metrics(
    ranked_dois: list[str],
    expected_available: set[str],
    top_k: int,
) -> dict[str, float | int | bool | None]:
    relevant_ranks = [
        rank
        for rank, doi in enumerate(ranked_dois[:top_k], start=1)
        if doi and doi in expected_available
    ]
    retrieved_relevant = {
        doi for doi in ranked_dois[:top_k] if doi and doi in expected_available
    }
    hit = bool(relevant_ranks)
    dcg = sum(1.0 / math.log2(rank + 1) for rank in relevant_ranks)
    ideal_count = min(len(expected_available), top_k)
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_count + 1))

    return {
        "hit": hit,
        "first_relevant_rank": relevant_ranks[0] if relevant_ranks else None,
        "precision_at_k": len(retrieved_relevant) / top_k,
        "recall_at_k": len(retrieved_relevant) / len(expected_available),
        "reciprocal_rank": 1.0 / relevant_ranks[0] if relevant_ranks else 0.0,
        "ndcg_at_k": dcg / idcg if idcg else 0.0,
        "retrieved_relevant_count": len(retrieved_relevant),
    }


def evaluate_retrieval(dataset: Path, top_k: int = 8) -> dict[str, Any]:
    """Evaluate document retrieval while separating corpus coverage from ranking quality.

    A benchmark DOI absent from the full-text/abstract indexed evidence corpus is
    reported as a corpus evidence-coverage gap. Metadata-only records remain searchable
    as bibliographic leads but do not satisfy a substantive evidence reference.
    """
    if top_k < 1:
        raise ValueError("top_k must be at least 1")
    if not dataset.exists():
        raise FileNotFoundError(dataset)

    cases: list[dict[str, Any]] = []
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
            expected = {
                normalize_doi(value)
                for value in item["expected_dois"]
                if normalize_doi(value)
            }
            if not expected:
                raise ValueError(f"Line {line_no} has no valid DOI in expected_dois")
            cases.append({**item, "_expected": expected})

    if not cases:
        raise ValueError("Evaluation dataset is empty")

    corpus_dois = _indexed_corpus_dois()
    total_expected = set().union(*(case["_expected"] for case in cases))
    available_expected = total_expected & corpus_dois
    total_expected_count = len(total_expected)
    coverage = (
        len(available_expected) / total_expected_count
        if total_expected_count else 0.0
    )

    reports: list[dict[str, Any]] = []
    evaluated: list[dict[str, float | int | bool | None]] = []
    end_to_end_hits = 0

    for item in cases:
        expected: set[str] = item["_expected"]
        expected_available = expected & corpus_dois
        expected_missing = expected - corpus_dois
        ranked_dois, ranked_titles = _ranked_document_dois(item["question"], top_k)

        # A positive retrieval hit is only meaningful when at least one labelled
        # relevant document is present in the indexed corpus.
        if expected_available:
            metrics = _case_metrics(ranked_dois, expected_available, top_k)
            evaluated.append(metrics)
            end_to_end_hits += int(bool(metrics["hit"]))
            hit: bool | None = bool(metrics["hit"])
        else:
            metrics = {
                "hit": None,
                "first_relevant_rank": None,
                "precision_at_k": None,
                "recall_at_k": None,
                "reciprocal_rank": None,
                "ndcg_at_k": None,
                "retrieved_relevant_count": 0,
            }
            hit = None

        # Preserve the query intent/category in the report for targeted diagnosis.
        reports.append({
            "question": item["question"],
            "topic": item.get("topic"),
            "hit": hit,
            "first_relevant_rank": metrics["first_relevant_rank"],
            "expected_dois": sorted(expected),
            "expected_dois_available_in_index": sorted(expected_available),
            "expected_dois_missing_from_index": sorted(expected_missing),
            "retrieved_dois": ranked_dois,
            "retrieved_titles": ranked_titles,
            "precision_at_k": metrics["precision_at_k"],
            "recall_at_k": metrics["recall_at_k"],
            "reciprocal_rank": metrics["reciprocal_rank"],
            "ndcg_at_k": metrics["ndcg_at_k"],
        })

    n_cases = len(cases)
    n_evaluated = len(evaluated)

    def mean(key: str) -> float | None:
        if not evaluated:
            return None
        return round(
            sum(float(item[key] or 0.0) for item in evaluated) / len(evaluated),
            4,
        )

    return {
        "dataset": str(dataset),
        "questions": n_cases,
        "evaluated_questions": n_evaluated,
        "questions_without_indexed_relevant_documents": n_cases - n_evaluated,
        "top_k": top_k,
        "corpus_doi_coverage": round(coverage, 4),
        "indexed_expected_dois": len(available_expected),
        "total_expected_dois": total_expected_count,
        "hit_rate_at_k": mean("hit"),
        "mean_reciprocal_rank": mean("reciprocal_rank"),
        "mean_precision_at_k": mean("precision_at_k"),
        "mean_recall_at_k": mean("recall_at_k"),
        "mean_ndcg_at_k": mean("ndcg_at_k"),
        "end_to_end_hit_rate_at_k": round(end_to_end_hits / n_cases, 4),
        "per_question": reports,
        "interpretation": (
            "Ranking metrics are calculated only for questions with at least one "
            "expected DOI present in the indexed full-text/abstract evidence corpus. "
            "Corpus DOI coverage and end-to-end hit rate expose missing-source gaps. "
            "Retrieval diagnostics do not measure synthesis correctness or trading performance."
        ),
    }
