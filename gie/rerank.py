from __future__ import annotations

from typing import Any, Iterable


def reciprocal_rank_fusion(
    vector_rows: Iterable[dict[str, Any]],
    lexical_rows: Iterable[dict[str, Any]],
    k: int = 60,
    vector_weight: float = 1.0,
    text_weight: float = 1.0,
) -> list[dict[str, Any]]:
    """Fuse independently ranked vector and full-text result lists with RRF."""
    if k < 1:
        raise ValueError("RRF k must be at least 1")
    if vector_weight < 0 or text_weight < 0 or vector_weight + text_weight == 0:
        raise ValueError("RRF weights must be non-negative and at least one must be positive")

    fused: dict[int, dict[str, Any]] = {}
    for rank, row in enumerate(vector_rows, start=1):
        item = dict(row)
        item["vector_rank"] = rank
        item["vector_score"] = float(item.get("vector_score") or 0)
        fused[int(item["id"])] = item

    for rank, row in enumerate(lexical_rows, start=1):
        key = int(row["id"])
        if key not in fused:
            fused[key] = dict(row)
        fused[key]["text_rank"] = rank
        fused[key]["text_score"] = float(row.get("text_score") or 0)

    normalizer = (vector_weight + text_weight) / (k + 1)
    for item in fused.values():
        raw_score = 0.0
        if item.get("vector_rank"):
            raw_score += vector_weight / (k + int(item["vector_rank"]))
        if item.get("text_rank"):
            raw_score += text_weight / (k + int(item["text_rank"]))
        item["rrf_score"] = raw_score
        item["combined_score"] = min(1.0, raw_score / normalizer)

    return sorted(fused.values(), key=lambda x: x["combined_score"], reverse=True)
