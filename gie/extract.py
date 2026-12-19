from __future__ import annotations
import logging
import re
from pathlib import Path
from typing import Any
from bs4 import BeautifulSoup
try:
    import pymupdf as fitz
except ImportError:  # Compatibility with older PyMuPDF installations.
    import fitz

try:
    import trafilatura
except ImportError:
    trafilatura = None

log = logging.getLogger(__name__)


def extract_pdf(path: Path) -> tuple[str, dict[str, Any]]:
    pages: list[str] = []
    meta: dict[str, Any] = {}
    with fitz.open(path) as pdf:
        meta = dict(pdf.metadata or {})
        for page_number, page in enumerate(pdf, start=1):
            text = page.get_text("text", sort=True)
            if text.strip():
                pages.append(f"\n\n[PAGE {page_number}]\n{text}")
    text = "\n".join(pages).strip()
    if len(text) < 150:
        raise ValueError("PDF produced almost no selectable text; likely scanned/image PDF. OCR is not enabled in Stage 1.")
    return normalize_text(text), meta


def extract_html(html: str, url: str) -> tuple[str, dict[str, Any]]:
    metadata: dict[str, Any] = {"url": url}
    soup = BeautifulSoup(html, "html.parser")
    for key, attr in (("title", "property"), ("description", "name"), ("author", "name"), ("published_at", "property")):
        candidates = {
            "title": [soup.find("meta", attrs={"property": "og:title"}), soup.find("title")],
            "description": [soup.find("meta", attrs={"name": "description"}), soup.find("meta", attrs={"property": "og:description"})],
            "author": [soup.find("meta", attrs={"name": "author"}), soup.find("meta", attrs={"property": "article:author"})],
            "published_at": [soup.find("meta", attrs={"property": "article:published_time"}), soup.find("time", attrs={"datetime": True})],
        }[key]
        for element in candidates:
            if element:
                metadata[key] = element.get(attr) or element.get("content") or element.get("datetime") or element.get_text(" ", strip=True)
                if metadata[key]:
                    break
    extracted = trafilatura.extract(html, url=url, include_comments=False, include_tables=True,
                                    favor_precision=True, output_format="txt") if trafilatura else None
    if not extracted:
        for node in soup(["script", "style", "nav", "footer", "header", "noscript", "svg"]):
            node.decompose()
        extracted = soup.get_text("\n", strip=True)
    text = normalize_text(extracted or "")
    if len(text) < 300:
        raise ValueError("Article extraction returned too little text; page may be a landing page, blocked or JS-only.")
    return text, metadata


def normalize_text(text: str) -> str:
    text = text.replace("\x00", " ").replace("\u00ad", "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
