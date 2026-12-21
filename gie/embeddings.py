from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Sequence

from .config import get_settings

log = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _model():
    # Hugging Face reads this setting when its Hub package is imported. Xet
    # transfers have been unreliable on some networks; use the standard Hub
    # download path by default, while allowing an explicit user override.
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

    from fastembed import TextEmbedding

    settings = get_settings()
    cache_dir = Path(
        os.environ.get(
            "FASTEMBED_CACHE_PATH",
            str(Path.home() / ".cache" / "fastembed"),
        )
    ).expanduser()
    cache_dir.mkdir(parents=True, exist_ok=True)

    log.info("Loading lightweight ONNX embedding model %s", settings.embedding_model)
    log.info("Persistent FastEmbed model cache: %s", cache_dir)
    model = TextEmbedding(
        model_name=settings.embedding_model,
        cache_dir=str(cache_dir),
    )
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
