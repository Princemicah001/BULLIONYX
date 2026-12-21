"""Remote text embeddings for PostgreSQL pgvector.

The chat model and embedding model are deliberately separate services.
Vectors stored in one corpus must all come from the same embedding model
and dimensionality. The current schema defaults to 384 dimensions.
"""
from __future__ import annotations

from functools import lru_cache
from math import isfinite
from typing import Sequence

from .config import get_settings


def embeddings_configured() -> bool:
    settings = get_settings()
    return bool(getattr(settings, "embedding_api_key", "").strip() and getattr(settings, "embedding_model", "").strip())


@lru_cache(maxsize=2)
def _client(api_key: str, base_url: str, timeout: int):
    from openai import OpenAI

    return OpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=timeout,
        max_retries=2,
    )


def _get_client():
    settings = get_settings()
    if not settings.embedding_api_key.strip():
        raise RuntimeError(
            "Dense vector search is not configured. Set EMBEDDING_API_KEY and "
            "EMBEDDING_MODEL, then run gie vectorize to populate pgvector."
        )
    return _client(
        settings.embedding_api_key,
        settings.embedding_base_url,
        settings.embedding_timeout_seconds,
    )


def embed_texts(texts: Sequence[str]) -> list[list[float]]:
    """Embed a list of passages, batching requests and validating vector shape."""
    clean = [str(text or "").strip() for text in texts]
    if not clean:
        return []
    if any(not text for text in clean):
        raise ValueError("Embedding input cannot contain empty text.")

    settings = get_settings()
    expected_dimension = int(settings.embedding_dimension)
    batch_size = max(1, min(int(settings.embedding_batch_size), 256))
    client = _get_client()
    output: list[list[float]] = []

    for start in range(0, len(clean), batch_size):
        batch = clean[start : start + batch_size]
        response = client.embeddings.create(
            model=settings.embedding_model,
            input=batch,
            dimensions=expected_dimension,
            encoding_format="float",
        )
        ordered = sorted(response.data, key=lambda item: item.index)
        if len(ordered) != len(batch):
            raise RuntimeError(
                f"Embedding provider returned {len(ordered)} vectors for {len(batch)} inputs."
            )
        for item in ordered:
            vector = [float(value) for value in item.embedding]
            if len(vector) != expected_dimension:
                raise RuntimeError(
                    f"Embedding model returned {len(vector)} dimensions; "
                    f"PostgreSQL expects {expected_dimension}. Recheck EMBEDDING_MODEL "
                    "and EMBEDDING_DIMENSION before indexing."
                )
            if not all(isfinite(value) for value in vector):
                raise RuntimeError("Embedding provider returned a non-finite vector value.")
            output.append(vector)

    return output


def embed_query(query: str) -> list[float]:
    if not query or not query.strip():
        raise ValueError("Embedding query must contain text.")
    return embed_texts([query.strip()])[0]
