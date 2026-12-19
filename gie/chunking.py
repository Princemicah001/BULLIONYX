from __future__ import annotations
import re
from dataclasses import dataclass

@dataclass
class Chunk:
    index: int
    heading: str | None
    content: str
    approx_tokens: int


def _sentences(text: str) -> list[str]:
    # Conservative sentence segmentation; preserve decimals and common abbreviations reasonably well.
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9(\[])", text)
    return [p.strip() for p in parts if p.strip()]


def semantic_chunks(text: str, max_tokens: int = 420, overlap_tokens: int = 65) -> list[Chunk]:
    """Heading-aware, sentence-preserving chunks. Token counts are estimated at ~4 chars/token."""
    if max_tokens < 80 or overlap_tokens < 0 or overlap_tokens >= max_tokens:
        raise ValueError("Require max_tokens >= 80 and 0 <= overlap_tokens < max_tokens")

    sections: list[tuple[str | None, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        is_heading = bool(re.match(r"^(#{1,6}\s+|\d+(?:\.\d+)*[.)]?\s+[A-Z]|[A-Z][A-Z0-9 ,:/()'’-]{5,90}$)", line))
        if is_heading and current_lines:
            sections.append((current_heading, current_lines))
            current_lines = []
            current_heading = re.sub(r"^#{1,6}\s+", "", line).strip()
        elif is_heading:
            current_heading = re.sub(r"^#{1,6}\s+", "", line).strip()
        else:
            current_lines.append(line)
    if current_lines:
        sections.append((current_heading, current_lines))
    if not sections:
        sections = [(None, [text])]

    chunks: list[Chunk] = []
    for heading, lines in sections:
        sentences = _sentences(" ".join(lines))
        if not sentences:
            continue
        current: list[str] = []
        current_chars = 0
        for sentence in sentences:
            sentence_chars = len(sentence)
            if current and (current_chars + sentence_chars) > max_tokens * 4:
                body = " ".join(current).strip()
                chunks.append(Chunk(len(chunks), heading, body, max(1, round(len(body) / 4))))
                # Carry a sentence-aligned tail into the next chunk.
                overlap: list[str] = []
                overlap_chars = 0
                for previous in reversed(current):
                    if overlap_chars + len(previous) > overlap_tokens * 4:
                        break
                    overlap.insert(0, previous)
                    overlap_chars += len(previous)
                current = overlap
                current_chars = overlap_chars
            current.append(sentence)
            current_chars += sentence_chars
        if current:
            body = " ".join(current).strip()
            chunks.append(Chunk(len(chunks), heading, body, max(1, round(len(body) / 4))))
    return chunks
