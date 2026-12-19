from __future__ import annotations

import math
import re
from dataclasses import dataclass


@dataclass
class Chunk:
    index: int
    heading: str | None
    content: str
    approx_tokens: int


def _sentences(text: str) -> list[str]:
    """Split prose at likely sentence boundaries without breaking common abbreviations."""
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []

    marker = "\uE000"
    protected: dict[str, str] = {}

    def hide(match: re.Match[str]) -> str:
        token = f"{marker}{len(protected)}{marker}"
        protected[token] = match.group(0)
        return token

    # Protect decimals, initialisms and common abbreviations before splitting.
    text = re.sub(r"(?<=\d)\.(?=\d)", hide, text)
    text = re.sub(r"\b(?:[A-Z]\.){2,}", hide, text)
    text = re.sub(
        r"\b(?:e\.g|i\.e|etc|vs|mr|mrs|ms|dr|prof|fig|eq|no|approx)\.",
        hide,
        text,
        flags=re.IGNORECASE,
    )

    parts = re.split(r'(?<=[.!?])\s+(?=[A-Za-z0-9“"\'(\[])', text)
    for index, part in enumerate(parts):
        for token, original in protected.items():
            part = part.replace(token, original)
        parts[index] = part.strip()
    return [part for part in parts if part]


def _split_oversized_sentence(sentence: str, max_chars: int) -> list[str]:
    """Split a single very long sentence on word boundaries, with a hard character cap."""
    if len(sentence) <= max_chars:
        return [sentence]

    pieces: list[str] = []
    current = ""
    for word in sentence.split():
        # A pathological token (for example a minified URL) must not exceed the cap.
        word_parts = [word[i : i + max_chars] for i in range(0, len(word), max_chars)]
        for part in word_parts:
            candidate = f"{current} {part}".strip()
            if current and len(candidate) > max_chars:
                pieces.append(current)
                current = part
            else:
                current = candidate
    if current:
        pieces.append(current)
    return pieces


def semantic_chunks(text: str, max_tokens: int = 420, overlap_tokens: int = 65) -> list[Chunk]:
    """Create heading-aware, sentence-aligned chunks with bounded overlap and size.

    Token counts are estimates (approximately four characters per token). No chunk
    exceeds the configured estimated-token budget, including documents containing
    a single unusually long sentence or unbroken token.
    """
    if max_tokens < 80 or overlap_tokens < 0 or overlap_tokens >= max_tokens:
        raise ValueError("Require max_tokens >= 80 and 0 <= overlap_tokens < max_tokens")

    max_chars = max_tokens * 4
    overlap_chars = overlap_tokens * 4
    sections: list[tuple[str | None, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []

    heading_pattern = re.compile(
        r"^(#{1,6}\s+|\d+(?:\.\d+)*[.)]?\s+[A-Z]|[A-Z][A-Z0-9 ,:/()'’\-]{5,90}$)"
    )
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        is_heading = bool(heading_pattern.match(line))
        if is_heading:
            if current_lines:
                sections.append((current_heading, current_lines))
                current_lines = []
            current_heading = re.sub(r"^#{1,6}\s+", "", line).strip()
        else:
            current_lines.append(line)

    if current_lines:
        sections.append((current_heading, current_lines))
    if not sections and text.strip():
        sections = [(None, [text.strip()])]

    chunks: list[Chunk] = []
    for heading, lines in sections:
        sentences = _sentences(" ".join(lines))
        bounded_sentences = [
            piece
            for sentence in sentences
            for piece in _split_oversized_sentence(sentence, max_chars)
        ]

        current: list[str] = []
        current_chars = 0
        for sentence in bounded_sentences:
            sentence_chars = len(sentence)
            candidate_chars = current_chars + (1 if current else 0) + sentence_chars
            if current and candidate_chars > max_chars:
                body = " ".join(current).strip()
                chunks.append(
                    Chunk(len(chunks), heading, body, max(1, math.ceil(len(body) / 4)))
                )

                # Carry a sentence-aligned tail forward without exceeding the budget.
                overlap: list[str] = []
                overlap_size = 0
                for previous in reversed(current):
                    added_size = len(previous) + (1 if overlap else 0)
                    if overlap_size + added_size > overlap_chars:
                        break
                    overlap.insert(0, previous)
                    overlap_size += added_size

                # Do not emit an overlap-only chunk when the next sentence will not fit.
                if overlap and overlap_size + 1 + sentence_chars > max_chars:
                    overlap = []
                    overlap_size = 0
                current = overlap
                current_chars = overlap_size

            current.append(sentence)
            current_chars += sentence_chars + (1 if len(current) > 1 else 0)

        if current:
            body = " ".join(current).strip()
            chunks.append(
                Chunk(len(chunks), heading, body, max(1, math.ceil(len(body) / 4)))
            )

    return chunks
