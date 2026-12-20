"""Fast batch indexer for accepted, rights-cleared documents.

Single PostgreSQL connection; embeds chunks in batches and saves
incrementally so progress is visible.

Usage:

    .venv/bin/python scripts/fast_index.py [--embed-batch 200] [--limit N]
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from pgvector import Vector
from psycopg.rows import dict_row

from gie.chunking import semantic_chunks
from gie.config import get_settings
from gie.db import connect, docs_for_index, stats
from gie.embeddings import embed_texts


RIGHTS_STATES = {
    "approved_internal_indexing", "public_domain",
    "open_license_verified", "permission_granted",
}


def eligible_docs(conn, limit: int | None = None) -> list[dict[str, Any]]:
    """Return accepted, rights-cleared docs not yet indexed."""
    return list(conn.execute(
        """SELECT id,title,canonical_url,author,published_at,extracted_text,
                  metadata,score_total,human_decision,document_type,content_type
             FROM documents
            WHERE extracted_text IS NOT NULL
              AND status IN ('scored','extracted','downloaded')
              AND human_decision='accept'
              AND metadata->>'rights_review' = ANY(%s)
            ORDER BY COALESCE(human_score, score_total) DESC NULLS LAST
            """ + (f"LIMIT {int(limit)}" if limit else ""),
        (list(RIGHTS_STATES),),
    ).fetchall())


def chunk_doc(row: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Chunk a single document; return (chunk records, embedding inputs)."""
    text = row.get("extracted_text") or ""
    chunks = semantic_chunks(text)
    records = []
    inputs = []
    for chunk in chunks:
        inp = (
            "Title: " + row["title"] + "\nSection: " + (chunk.heading or "") + "\n" + chunk.content
        )
        records.append({
            "index": chunk.index, "heading": chunk.heading, "content": chunk.content,
            "search_text": inp, "approx_tokens": chunk.approx_tokens,
            "metadata": {
                "title": row["title"], "canonical_url": row["canonical_url"],
                "published_at": str(row.get("published_at") or ""),
                "author": row.get("author") or "", "source_score": row.get("score_total"),
                "document_type": row.get("document_type") or "",
                "content_type": row.get("content_type") or "",
                "evidence_scope": "abstract_only" if row.get("content_type") == "metadata_only" else "full_text",
            },
        })
        inputs.append(inp)
    return records, inputs


def main() -> int:
    parser = argparse.ArgumentParser(description="Fast batch index accepted documents into pgvector")
    parser.add_argument("--embed-batch", type=int, default=200, help="texts per embedding call")
    parser.add_argument("--limit", type=int, default=None, help="max documents to index")
    args = parser.parse_args()

    with connect() as conn:
        docs = eligible_docs(conn, limit=args.limit)
        print(f"Eligible accepted docs to index: {len(docs)}")
        if not docs:
            print("Nothing to index.")
            return 0

        counters = {"docs": 0, "chunks": 0}
        buffer: list[tuple[str, list[dict[str, Any]]]] = []
        inputs_buffer: list[str] = []
        inputs_len = 0

        with conn.cursor() as cur:
            for row in docs:
                doc_id = str(row["id"])
                if len(row.get("extracted_text") or "") < 150:
                    continue
                records, inputs = chunk_doc(row)
                if not records:
                    continue
                buffer.append((doc_id, records))
                inputs_buffer.extend(inputs)
                inputs_len += len(inputs)

                if inputs_len >= args.embed_batch:
                    vecs = embed_texts(inputs_buffer)
                    offset = 0
                    for bid, (doc_id, recs) in enumerate(buffer):
                        doc_vecs = vecs[offset:offset + len(recs)]
                        offset += len(recs)
                        # Delete existing chunks for this doc (idempotent re-index)
                        cur.execute("DELETE FROM chunks WHERE document_id=%s", (doc_id,))
                        for rec, vec in zip(recs, doc_vecs):
                            cur.execute(
                                """INSERT INTO chunks(document_id, chunk_index, heading, content,
                                                       search_text, approx_tokens, embedding, metadata)
                                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                                (doc_id, rec["index"], rec["heading"], rec["content"],
                                 rec["search_text"], rec["approx_tokens"],
                                 Vector(vec), json.dumps(rec["metadata"])),
                            )
                        cur.execute(
                            "UPDATE documents SET indexed_at=NOW(), status='indexed', updated_at=NOW() WHERE id=%s",
                            (doc_id,),
                        )
                        counters["chunks"] += len(recs)
                        counters["docs"] += 1
                    conn.commit()
                    print(f"  flushed: {counters['docs']} docs / {counters['chunks']} chunks", flush=True)
                    buffer = []
                    inputs_buffer = []
                    inputs_len = 0

            # Flush remainder.
            if buffer:
                vecs = embed_texts(inputs_buffer)
                offset = 0
                for doc_id, recs in buffer:
                    doc_vecs = vecs[offset:offset + len(recs)]
                    offset += len(recs)
                    cur.execute("DELETE FROM chunks WHERE document_id=%s", (doc_id,))
                    for rec, vec in zip(recs, doc_vecs):
                        cur.execute(
                            """INSERT INTO chunks(document_id, chunk_index, heading, content,
                                                   search_text, approx_tokens, embedding, metadata)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                            (doc_id, rec["index"], rec["heading"], rec["content"],
                             rec["search_text"], rec["approx_tokens"],
                             Vector(vec), json.dumps(rec["metadata"])),
                        )
                    cur.execute(
                        "UPDATE documents SET indexed_at=NOW(), status='indexed', updated_at=NOW() WHERE id=%s",
                        (doc_id,),
                    )
                    counters["chunks"] += len(recs)
                    counters["docs"] += 1
                conn.commit()
                print(f"  flushed final: {counters['docs']} docs / {counters['chunks']} chunks", flush=True)

    print(json.dumps({
        "documents_indexed": counters["docs"],
        "chunks_indexed": counters["chunks"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
