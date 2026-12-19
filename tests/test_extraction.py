from pathlib import Path
from types import SimpleNamespace

import pytest

from gie import extract


class FakePage:
    def __init__(self, native_text="", ocr_text="", ocr_error=None, images=True):
        self.native_text = native_text
        self.ocr_text = ocr_text
        self.ocr_error = ocr_error
        self.images = images
        self.ocr_calls = 0

    def get_text(self, kind="text", sort=False, textpage=None):
        return self.ocr_text if textpage is not None else self.native_text

    def get_images(self, full=True):
        return [("fake-image",)] if self.images else []

    def get_drawings(self):
        return []

    def get_textpage_ocr(self, language, dpi, full):
        self.ocr_calls += 1
        if self.ocr_error:
            raise RuntimeError(self.ocr_error)
        return object()


class FakePDF:
    metadata = {"title": "Scanned market research"}

    def __init__(self, pages):
        self.pages = pages

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def __len__(self):
        return len(self.pages)

    def __iter__(self):
        return iter(self.pages)


def _settings(**overrides):
    values = {
        "ocr_enabled": True,
        "ocr_languages": "eng",
        "ocr_dpi": 200,
        "ocr_max_pages": 500,
        "ocr_min_page_chars": 30,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_extract_pdf_ocr_processes_image_only_pages_and_records_provenance(monkeypatch):
    recognised = "Gold prices and real interest rates are discussed in this research. " * 8
    page = FakePage(native_text="", ocr_text=recognised)
    monkeypatch.setattr(extract.fitz, "open", lambda path: FakePDF([page]))
    monkeypatch.setattr(extract, "get_settings", lambda: _settings())

    text, metadata = extract.extract_pdf(Path("scanned.pdf"))

    assert "Gold prices" in text
    assert page.ocr_calls == 1
    assert metadata["_extraction"]["method"] == "pymupdf+ocr"
    assert metadata["_extraction"]["ocr_pages"] == [1]
    assert metadata["_extraction"]["complete"] is True


def test_extract_pdf_skips_ocr_when_native_text_is_sufficient(monkeypatch):
    native = "This paper discusses gold, the US dollar and interest rates. " * 8
    page = FakePage(native_text=native, images=True)
    monkeypatch.setattr(extract.fitz, "open", lambda path: FakePDF([page]))
    monkeypatch.setattr(extract, "get_settings", lambda: _settings())

    text, metadata = extract.extract_pdf(Path("native.pdf"))

    assert "US dollar" in text
    assert page.ocr_calls == 0
    assert metadata["_extraction"]["method"] == "pymupdf"


def test_extract_pdf_reports_ocr_unavailable_for_scanned_document(monkeypatch):
    page = FakePage(native_text="", ocr_error="Tesseract language data unavailable")
    monkeypatch.setattr(extract.fitz, "open", lambda path: FakePDF([page]))
    monkeypatch.setattr(extract, "get_settings", lambda: _settings())

    with pytest.raises(extract.OCRUnavailableError, match="Install Tesseract"):
        extract.extract_pdf(Path("scanned.pdf"))


def test_extract_pdf_does_not_mark_native_text_document_complete_when_image_page_ocr_fails(monkeypatch):
    native = "This paper discusses gold, the US dollar and interest rates. " * 8
    scanned = FakePage(native_text="", ocr_error="Tesseract language data unavailable")
    text_page = FakePage(native_text=native, images=False)
    monkeypatch.setattr(extract.fitz, "open", lambda path: FakePDF([scanned, text_page]))
    monkeypatch.setattr(extract, "get_settings", lambda: _settings())

    with pytest.raises(extract.OCRIncompleteError) as error:
        extract.extract_pdf(Path("mixed.pdf"))

    assert error.value.extraction_metadata["complete"] is False
    assert error.value.extraction_metadata["ocr_error"]


def test_extract_pdf_does_not_ignore_scanned_pages_when_ocr_is_disabled(monkeypatch):
    native = "This paper discusses gold, the US dollar and interest rates. " * 8
    scanned = FakePage(native_text="", ocr_text="Recognised words from scanned page. " * 10)
    text_page = FakePage(native_text=native, images=False)
    monkeypatch.setattr(extract.fitz, "open", lambda path: FakePDF([scanned, text_page]))
    monkeypatch.setattr(extract, "get_settings", lambda: _settings(ocr_enabled=False))

    with pytest.raises(extract.OCRIncompleteError) as error:
        extract.extract_pdf(Path("ocr-disabled.pdf"))

    assert error.value.extraction_metadata["complete"] is False
    assert error.value.extraction_metadata["ocr_skipped_pages"] == [1]
