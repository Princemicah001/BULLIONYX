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

from .config import get_settings

log = logging.getLogger(__name__)


class OCRUnavailableError(ValueError):
    """A scanned PDF needs OCR, but the OCR engine could not process it."""

    def __init__(self, message: str, extraction_metadata: dict[str, Any] | None = None):
        super().__init__(message)
        self.extraction_metadata = extraction_metadata or {}

    def __reduce__(self):
        # Preserve page-level OCR diagnostics when this error crosses a
        # ProcessPoolExecutor boundary.
        return (self.__class__, (str(self), self.extraction_metadata))


class OCRIncompleteError(OCRUnavailableError):
    """A PDF contains pages that were skipped or not successfully OCRed."""


def extract_pdf(path: Path) -> tuple[str, dict[str, Any]]:
    """Extract selectable PDF text and OCR image-only pages when configured.

    PyMuPDF uses Tesseract for OCR. OCR is attempted only on pages with very
    little native text and image/vector content. The OCR result is recorded in
    metadata so downstream review can distinguish native from OCR text.
    """
    settings = get_settings()
    pages: list[str] = []
    meta: dict[str, Any] = {}
    ocr_pages: list[int] = []
    ocr_skipped_pages: list[int] = []
    ocr_error: str | None = None
    page_count = 0

    with fitz.open(path) as pdf:
        meta = dict(pdf.metadata or {})
        page_count = len(pdf)
        for page_number, page in enumerate(pdf, start=1):
            text = page.get_text("text", sort=True)
            native_text = text.strip()

            if len(native_text) < settings.ocr_min_page_chars:
                try:
                    has_images = bool(page.get_images(full=True))
                except Exception:
                    has_images = False
                if not has_images:
                    try:
                        has_images = len(page.get_drawings()) >= 500
                    except Exception:
                        has_images = False

                if has_images:
                    if not settings.ocr_enabled or page_number > settings.ocr_max_pages:
                        ocr_skipped_pages.append(page_number)
                    else:
                        try:
                            text_page = page.get_textpage_ocr(
                                language=settings.ocr_languages,
                                dpi=settings.ocr_dpi,
                                full=not bool(native_text),
                            )
                            ocr_text = page.get_text("text", textpage=text_page, sort=True)
                            ocr_pages.append(page_number)
                            if len(ocr_text.strip()) > len(native_text):
                                text = ocr_text
                        except Exception as exc:
                            ocr_error = str(exc)
                            log.warning("OCR failed for %s page %s: %s", path.name, page_number, exc)

            if text.strip():
                pages.append(f"\n\n[PAGE {page_number}]\n{text}")

    extracted = "\n".join(pages).strip()
    extraction_meta = {
        "method": "pymupdf+ocr" if ocr_pages else "pymupdf",
        "page_count": page_count,
        "ocr_enabled": bool(settings.ocr_enabled),
        "ocr_language": settings.ocr_languages if settings.ocr_enabled else None,
        "ocr_dpi": settings.ocr_dpi if settings.ocr_enabled else None,
        "ocr_pages": ocr_pages,
        "ocr_page_count": len(ocr_pages),
        "ocr_skipped_pages": ocr_skipped_pages,
        "ocr_error": ocr_error,
        "complete": not bool(ocr_skipped_pages) and not bool(ocr_error),
    }
    meta["_extraction"] = extraction_meta

    if not extraction_meta["complete"]:
        detail = (
            f"Skipped OCR pages: {ocr_skipped_pages}"
            if ocr_skipped_pages else f"OCR error: {ocr_error}"
        )
        instruction = (
            "Install Tesseract and its language data, then retry."
            if ocr_error else
            "Increase OCR_MAX_PAGES or enable OCR, then retry."
        )
        raise OCRIncompleteError(
            f"PDF extraction is incomplete; all image-based pages require OCR. {detail} {instruction}",
            extraction_meta,
        )

    if len(extracted) < 150:
        detail = f"OCR error: {ocr_error}" if ocr_error else "Selectable text is insufficient."
        raise OCRUnavailableError(
            "PDF produced too little usable text; OCR or PDF integrity review is required. "
            + detail
            + " Install Tesseract and its language data, then retry.",
            extraction_meta,
        )
    return normalize_text(extracted), meta


def extract_html(html: str, url: str) -> tuple[str, dict[str, Any]]:
    metadata: dict[str, Any] = {"url": url}
    soup = BeautifulSoup(html, "html.parser")
    # Prefer the page's actual article heading/title over Open Graph branding.
    title_candidates = [
        ("h1", soup.find("h1")),
        ("html_title", soup.find("title")),
        ("og_title", soup.find("meta", attrs={"property": "og:title"})),
    ]
    for source, element in title_candidates:
        if not element:
            continue
        value = element.get("content") or element.get_text(" ", strip=True)
        value = re.sub(r"\s+", " ", value).strip(" |–—-")
        if value and value.lower() not in {"home", "homepage", "untitled", "article"}:
            metadata["title"] = value
            metadata["title_source"] = source
            break

    metadata_candidates = {
        "description": [soup.find("meta", attrs={"name": "description"}), soup.find("meta", attrs={"property": "og:description"})],
        "author": [soup.find("meta", attrs={"name": "author"}), soup.find("meta", attrs={"property": "article:author"})],
        "published_at": [soup.find("meta", attrs={"property": "article:published_time"}), soup.find("time", attrs={"datetime": True})],
    }
    for key, candidates in metadata_candidates.items():
        for element in candidates:
            if element:
                value = element.get("content") or element.get("datetime") or element.get_text(" ", strip=True)
                if value:
                    metadata[key] = value.strip()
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
