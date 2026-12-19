from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .rag import retrieve


def normalize_doi(value: str | None) -> str:
    if not value:
        return ""
    doi = str(value).strip().lower()
    doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", doi)
    return doi.rstrip(" .;/")


def evaluate_retrieval(dataset: Path, top_k: int = 8) -> dict[str, Any]:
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
                raise ValueError(f"Line {line_no} requires question and non-empty expected_dois")
            cases.append(item)

    if not cases:
        raise ValueError("Evaluation dataset is empty")

    reports: list[dict[str, Any]] = []
    hits = 0
    reciprocal_ranks: list[float] = []
    recalls: list[float] = []
    for item in cases:
        expected = {normalize_doi(x) for x in item["expected_dois"] if normalize_doi(x)}
        rows = retrieve(item["question"], top_k=top_k)
        ranked_dois: list[str] = []
        ranked_titles: list[str] = []
        seen_docs: set[str] = set()
        for row in rows:
            doc_id = str(row["document_id"])
            if doc_id in seen_docs:
                continue
            seen_docs.add(doc_id)
            doi = normalize_doi(row.get("doi"))
            ranked_dois.append(doi)
            ranked_titles.append(str(row.get("title") or ""))

        relevant_ranks = [i + 1 for i, doi in enumerate(ranked_dois) if doi in expected]
        is_hit = bool(relevant_ranks)
        hits += int(is_hit)
        reciprocal_ranks.append(1.0 / relevant_ranks[0] if relevant_ranks else 0.0)
        found = len(set(ranked_dois) & expected)
        recalls.append(found / len(expected) if expected else 0.0)
        reports.append({
            "question": item["question"],
            "hit": is_hit,
            "first_relevant_rank": relevant_ranks[0] if relevant_ranks else None,
            "expected_dois": sorted(expected),
            "retrieved_dois": ranked_dois,
            "retrieved_titles": ranked_titles,
        })

    n = len(cases)
    return {
        "dataset": str(dataset),
        "questions": n,
        "top_k": top_k,
        "hit_rate_at_k": round(hits / n, 4),
        "mean_reciprocal_rank": round(sum(reciprocal_ranks) / n, 4),
        "mean_recall_at_k": round(sum(recalls) / n, 4),
        "per_question": reports,
        "interpretation": "Retrieval diagnostics only. This does not measure answer correctness or trading performance.",
    }
