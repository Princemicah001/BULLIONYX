"""Batch index all human-approved, rights-cleared documents into pgvector.

Repeatedly calls ``gie.index.index_documents`` in batches until every eligible
document is chunked, embedded and stored. After each call the indexed documents
move to status='indexed', so the next call picks up the remaining batch.

Usage:

    .venv/bin/python scripts/batch_index.py --batch-size 500
"""
from __future__ import annotations

import argparse
import json
import sys

from gie.pipeline import index_documents


def main() -> int:
    parser = argparse.ArgumentParser(description="Batch index accepted documents into pgvector")
    parser.add_argument("--batch-size", type=int, default=500, help="Documents per index call")
    args = parser.parse_args()

    total_indexed = 0
    total_chunks = 0
    round_no = 0
    while True:
        round_no += 1
        result = index_documents(limit=args.batch_size)
        indexed = int(result.get("documents_indexed", 0))
        chunks = int(result.get("chunks_indexed", 0))
        seen = int(result.get("documents_seen", 0))
        print(
            f"round {round_no}: indexed={indexed} chunks={chunks} "
            f"eligible_seen={seen} (cumulative indexed={total_indexed + indexed})"
        )
        total_indexed += indexed
        total_chunks += chunks
        if indexed == 0:
            break
    print(json.dumps({
        "documents_indexed": total_indexed,
        "chunks_indexed": total_chunks,
        "rounds": round_no,
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
