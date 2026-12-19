from __future__ import annotations
import logging
from functools import lru_cache
from typing import Sequence
from .config import get_settings

log = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _model():
    from fastembed import TextEmbedding
    settings = get_settings()
    log.info("Loading lightweight ONNX embedding model %s", settings.embedding_model)
    model = TextEmbedding(model_name=settings.embedding_model)
    return model


def _as_vectors(generator) -> list[list[float]]:
    settings = get_settings()
    vectors: list[list[float]] = []
    for vector in generator:
        values = vector.tolist() if hasattr(vector, "tolist") else list(vector)
        if len(values) != settings.embedding_dimension:
            raise ValueError(
                f"Configured EMBEDDING_DIMENSION={settings.embedding_dimension}, model returned {len(values)}"
            )
        vectors.append([float(value) for value in values])
    return vectors


def embed_texts(texts: Sequence[str]) -> list[list[float]]:
    if not texts:
        return []
    # BGE document vectors are embedded without the query-specific instruction prefix.
    return _as_vectors(_model().embed(list(texts)))


def embed_query(query: str) -> list[float]:
    prompt = "Represent this sentence for searching relevant passages: " + query
    vectors = _as_vectors(_model().embed([prompt]))
    if not vectors:
        raise RuntimeError("Embedding model returned no query vector")
    return vectors[0]
