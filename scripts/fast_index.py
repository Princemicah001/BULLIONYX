"""Parallel chunking and batched indexing for all locally stored usable sources.

Chunk preparation runs in a bounded thread pool. Embedding remains a single,
batched model pipeline and PostgreSQL writes remain serial and transactional.
Source and review fields are preserved as provenance, not access gates.

Usage:
    .venv/bin/python scripts/fast_index.py --workers 20 --embed-batch 200
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from pgvector import Vector

from gie.db import connect
from gie.embeddings import embed_texts
from gie.chunking import semantic_chunks


def eligible_docs(conn, limit: int | None = None) -> list[dict[str, Any]]:
    """Return all non-duplicate records with a canonical URL not yet represented by chunks."""
    sql = """SELECT id,COALESCE(NULLIF(BTRIM(d.title), ''), d.canonical_url) AS title,
                    canonical_url,author,published_at,extracted_text,abstract,
                    CASE
                      WHEN length(btrim(COALESCE(extracted_text, ''))) >= 150
                        THEN extracted_text
                      WHEN NULLIF(BTRIM(abstract), '') IS NOT NULL
                        THEN abstract
                      ELSE concat_ws(E'\\n',
                        'Title: ' || COALESCE(NULLIF(BTRIM(d.title), ''), d.canonical_url),
                        CASE WHEN author IS NOT NULL AND author <> '' THEN 'Author: ' || author END,
                        CASE WHEN doi IS NOT NULL AND doi <> '' THEN 'DOI: ' || doi END,
                        CASE WHEN published_at IS NOT NULL THEN 'Published: ' || published_at::text END,
                        CASE WHEN metadata->>'source_name' IS NOT NULL THEN 'Source: ' || (metadata->>'source_name') END,
                        CASE WHEN extracted_text IS NOT NULL AND extracted_text <> ''
                          THEN 'Short/partial extraction: ' || extracted_text END
                      )
                    END AS index_text,
                    CASE
                      WHEN length(btrim(COALESCE(extracted_text, ''))) >= 150 THEN 'full_text'
                      WHEN NULLIF(BTRIM(abstract), '') IS NOT NULL THEN 'abstract_only'
                      ELSE 'metadata_only'
                    END AS index_scope,
                    metadata,score_total,human_decision,curation_decision,document_type,content_type
               FROM documents d
              WHERE d.status <> 'duplicate'
                AND COALESCE(d.content_type, '') <> 'duplicate_reference'
                AND NULLIF(BTRIM(d.canonical_url), '') IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.document_id=d.id)
              ORDER BY CASE
                         WHEN length(btrim(COALESCE(d.extracted_text, ''))) >= 150 THEN 0
                         WHEN NULLIF(BTRIM(d.abstract), '') IS NOT NULL THEN 1
                         ELSE 2
                       END,
                       COALESCE(d.score_total, 0) DESC"""
    if limit is not None:
        sql += f" LIMIT {max(1, int(limit))}"
    return list(conn.execute(sql).fetchall())

def chunk_doc(row: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Chunk one document. Safe to run concurrently; no DB/model calls occur here."""
    text = row.get("index_text") or row.get("extracted_text") or row.get("abstract") or ""
    chunks = semantic_chunks(text)
    records = []
    inputs = []
    for chunk in chunks:
        inp = (
            "Title: " + (row.get("title") or "") + "\nSection: "
            + (chunk.heading or "") + "\n" + chunk.content
        )
        records.append({
            "index": chunk.index,
            "heading": chunk.heading,
            "content": chunk.content,
            "search_text": inp,
            "approx_tokens": chunk.approx_tokens,
            "metadata": {
                "title": row.get("title") or "",
                "canonical_url": row.get("canonical_url"),
                "published_at": str(row.get("published_at") or ""),
                "author": row.get("author") or "",
                "source_score": row.get("score_total"),
                "document_type": row.get("document_type") or "",
                "content_type": row.get("content_type") or "",
                "evidence_scope": row.get("index_scope") or (
                    "abstract_only" if row.get("content_type") == "metadata_only" else "full_text"
                ),
            },
        })
        inputs.append(inp)
    return records, inputs


def flush_buffer(
    conn,
    cur,
    buffer: list[tuple[str, list[dict[str, Any]]]],
    inputs_buffer: list[str],
    counters: dict[str, int],
) -> None:
    """Embed one shared batch, then persist all its documents in one transaction."""
    if not buffer:
        return

    vectors = embed_texts(inputs_buffer)
    if len(vectors) != len(inputs_buffer):
        raise RuntimeError(
            f"Embedding count mismatch: expected {len(inputs_buffer)}, received {len(vectors)}"
        )

    offset = 0
    for doc_id, records in buffer:
        doc_vectors = vectors[offset:offset + len(records)]
        if len(doc_vectors) != len(records):
            raise RuntimeError(f"Embedding/document chunk mismatch for document {doc_id}")
        offset += len(records)

        cur.execute("DELETE FROM chunks WHERE document_id=%s", (doc_id,))
        for record, vector in zip(records, doc_vectors, strict=True):
            cur.execute(
                """INSERT INTO chunks(document_id, chunk_index, heading, content,
                                       search_text, approx_tokens, embedding, metadata)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                (
                    doc_id, record["index"], record["heading"], record["content"],
                    record["search_text"], record["approx_tokens"],
                    Vector(vector), json.dumps(record["metadata"]),
                ),
            )
        cur.execute(
            """UPDATE documents
                  SET indexed_at=NOW(), status='indexed', updated_at=NOW()
                WHERE id=%s""",
            (doc_id,),
        )
        counters["chunks"] += len(records)
        counters["docs"] += 1

    conn.commit()
    print(
        f"  flushed: {counters['docs']} docs / {counters['chunks']} chunks",
        flush=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Parallel chunking with serial batched embeddings and database writes"
    )
    parser.add_argument(
        "--embed-batch", type=int, default=200,
        help="chunk texts per embedding call (default: 200)",
    )
    parser.add_argument("--limit", type=int, default=None, help="maximum documents to index")
    parser.add_argument(
        "--workers", type=int, default=20,
        help="parallel document chunking threads (1-20; default: 20)",
    )
    args = parser.parse_args()

    if args.embed_batch < 1:
        parser.error("--embed-batch must be at least 1")
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    workers = min(20, args.workers)
    if args.workers > 20:
        print("Capping --workers at 20 to protect local memory and CPU.")

    with connect() as conn:
        docs = eligible_docs(conn, limit=args.limit)
        print(f"Usable documents ready to index: {len(docs)}")
        print(f"Chunk preparation workers: {workers}")
        print("Embedding workers: 1 (batched); database writers: 1")
        if not docs:
            print("Nothing to index.")
            return 0

        counters = {"docs": 0, "chunks": 0}
        buffer: list[tuple[str, list[dict[str, Any]]]] = []
        inputs_buffer: list[str] = []
        inputs_len = 0

        with ThreadPoolExecutor(
            max_workers=workers,
            thread_name_prefix="gie-chunk",
        ) as pool:
            with conn.cursor() as cur:
                # Bound in-flight chunk results to one worker-sized window. While
                # the main thread embeds a full batch, remaining workers can keep
                # preparing the other documents in this window.
                window_size = workers
                for start in range(0, len(docs), window_size):
                    window = docs[start:start + window_size]
                    results = pool.map(chunk_doc, window)
                    for row, (records, inputs) in zip(window, results, strict=True):
                        if not records:
                            continue
                        buffer.append((str(row["id"]), records))
                        inputs_buffer.extend(inputs)
                        inputs_len += len(inputs)

                        if inputs_len >= args.embed_batch:
                            flush_buffer(conn, cur, buffer, inputs_buffer, counters)
                            buffer = []
                            inputs_buffer = []
                            inputs_len = 0

                if buffer:
                    flush_buffer(conn, cur, buffer, inputs_buffer, counters)

    print(json.dumps({
        "documents_indexed": counters["docs"],
        "chunks_indexed": counters["chunks"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
