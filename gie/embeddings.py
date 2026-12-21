"""Legacy embedding shim.

BULLIONYX currently uses PostgreSQL GIN full-text retrieval and Groq for
cloud answer generation. This module intentionally does not download or run
local embedding models. Existing pgvector rows are retained as legacy data.
"""
from __future__ import annotations

from typing import Sequence


def embed_texts(texts: Sequence[str]) -> list[list[float]]:
    if not texts:
        return []
    raise RuntimeError(
        "Local embeddings are disabled. Index passages for PostgreSQL full-text "
        "retrieval; do not invoke a local embedding model."
    )


def embed_query(query: str) -> list[float]:
    raise RuntimeError(
        "Semantic vector query embeddings are disabled. Use PostgreSQL "
        "GIN-indexed full-text retrieval."
    )
