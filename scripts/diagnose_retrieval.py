#!/usr/bin/env python3
"""Read-only PostgreSQL full-text index and query-plan diagnostic.

Run:
    python scripts/diagnose_retrieval.py
"""
from __future__ import annotations

import json
from typing import Any

import psycopg
from psycopg.rows import dict_row

from gie.config import get_settings
from gie.search import grouped_tsquery

TEST_QUERIES = [
    "How do US real interest rates and the dollar influence gold prices?",
    "What happens to gold during Federal Reserve tightening cycles?",
    "How does CFTC speculative positioning relate to gold returns?",
]


def explain_query(query: str, use_grouped: bool) -> dict[str, Any]:
    settings = get_settings()
    if use_grouped:
        tsquery = grouped_tsquery(query)
        if not tsquery:
            return {"query": query, "mode": "grouped", "skipped": "fewer than two concepts"}
        predicate = "to_tsquery('english', %s)"
        parameter = tsquery
    else:
        predicate = "websearch_to_tsquery('english', %s)"
        parameter = query

    sql = f"""
        EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
        SELECT id
          FROM chunks
         WHERE to_tsvector('english', search_text) @@ {predicate}
         LIMIT 100
    """

    try:
        with psycopg.connect(
            settings.database_url,
            row_factory=dict_row,
            connect_timeout=5,
        ) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL statement_timeout = '20000ms'")
            conn.execute("SET LOCAL enable_seqscan = off")
            plan = conn.execute(sql, (parameter,)).fetchone()["QUERY PLAN"][0]
            return {
                "query": query,
                "mode": "grouped" if use_grouped else "strict",
                "execution_time_ms": plan.get("Execution Time"),
                "planning_time_ms": plan.get("Planning Time"),
                "plan": plan.get("Plan"),
            }
    except Exception as exc:
        return {
            "query": query,
            "mode": "grouped" if use_grouped else "strict",
            "error": f"{type(exc).__name__}: {exc}",
        }


def main() -> int:
    settings = get_settings()
    with psycopg.connect(
        settings.database_url,
        row_factory=dict_row,
        connect_timeout=5,
    ) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        indexes = conn.execute(
            """SELECT indexname, indexdef
                 FROM pg_indexes
                WHERE schemaname = current_schema()
                  AND tablename = 'chunks'
                ORDER BY indexname"""
        ).fetchall()
        index_sizes = conn.execute(
            """SELECT indexrelname AS indexname,
                      pg_size_pretty(pg_relation_size(indexrelid)) AS size
                 FROM pg_stat_user_indexes
                WHERE relname = 'chunks'
                ORDER BY pg_relation_size(indexrelid) DESC"""
        ).fetchall()

    report = {
        "read_only": True,
        "expected_index": "idx_chunks_fts",
        "gin_index_present": any(row["indexname"] == "idx_chunks_fts" for row in indexes),
        "indexes": [dict(row) for row in indexes],
        "index_sizes": [dict(row) for row in index_sizes],
        "query_plans": [
            explain_query(query, use_grouped=False) for query in TEST_QUERIES
        ] + [
            explain_query(query, use_grouped=True) for query in TEST_QUERIES
        ],
    }
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
