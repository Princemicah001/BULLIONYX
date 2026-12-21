#!/usr/bin/env python3
"""Benchmark PostgreSQL full-text RAG retrieval without invoking Groq.

Run:
    python scripts/benchmark_retrieval.py
    python scripts/benchmark_retrieval.py --runs 10 --warmups 2
"""
from __future__ import annotations

import argparse
import json
import statistics
import time
from typing import Any

from gie.rag import retrieve

DEFAULT_QUERIES = [
    "How do US real interest rates and the dollar influence gold prices?",
    "What happens to gold during Federal Reserve tightening cycles?",
    "How does CFTC speculative positioning relate to gold returns?",
    "What is the relationship between inflation expectations and XAUUSD?",
    "How do central bank gold purchases affect market demand?",
]


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = max(0, min(len(ordered) - 1, round((len(ordered) - 1) * p)))
    return ordered[index]


def benchmark(runs: int = 7, warmups: int = 1, top_k: int = 8) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    all_times: list[float] = []

    for query in DEFAULT_QUERIES:
        for _ in range(warmups):
            retrieve(query, top_k=top_k)

        timings: list[float] = []
        result_count = 0
        for _ in range(runs):
            started = time.perf_counter()
            rows = retrieve(query, top_k=top_k)
            elapsed = (time.perf_counter() - started) * 1000
            timings.append(elapsed)
            all_times.append(elapsed)
            result_count = len(rows)

        results.append({
            "query": query,
            "results_returned": result_count,
            "p50_ms": round(statistics.median(timings), 2),
            "p95_ms": round(percentile(timings, 0.95), 2),
            "min_ms": round(min(timings), 2),
            "max_ms": round(max(timings), 2),
        })

    return {
        "retrieval_engine": "PostgreSQL GIN full-text search",
        "llm_calls": 0,
        "embedding_model_downloads": 0,
        "runs_per_query": runs,
        "warmups_per_query": warmups,
        "top_k": top_k,
        "overall": {
            "queries": len(all_times),
            "p50_ms": round(statistics.median(all_times), 2),
            "p95_ms": round(percentile(all_times, 0.95), 2),
            "min_ms": round(min(all_times), 2),
            "max_ms": round(max(all_times), 2),
        },
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark indexed gold-research retrieval")
    parser.add_argument("--runs", type=int, default=7)
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--top-k", type=int, default=8)
    args = parser.parse_args()
    if args.runs < 1 or args.warmups < 0 or not 1 <= args.top_k <= 50:
        parser.error("runs must be >=1, warmups >=0 and top-k must be between 1 and 50")

    report = benchmark(args.runs, args.warmups, args.top_k)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
