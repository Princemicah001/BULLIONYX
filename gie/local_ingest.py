from __future__ import annotations
import logging
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from .config import get_settings
from .db import upsert_source, insert_or_update_document, existing_hash
from .extract import extract_pdf
from .scoring import score_document
from .utils import sha256_file, safe_filename

log = logging.getLogger(__name__)


def ingest_local_folder(folder: Path, recursive: bool = True) -> dict[str, int]:
    folder = folder.expanduser().resolve()
    if not folder.is_dir():
        raise NotADirectoryError(folder)
    settings = get_settings()
    source_id = upsert_source({
        "name": "User supplied local documents", "base_url": "file://local-upload",
        "domain": "local-upload", "category": "user_supplied_research", "trust_tier": "C2",
        "authority_base": 55, "access_mode": "local_upload",
        "notes": "Authority is neutral until source identity is verified during human review.",
    })
    files = list(folder.rglob("*.pdf") if recursive else folder.glob("*.pdf"))
    processed = duplicate = failed = 0
    for path in files:
        try:
            digest = sha256_file(path)
            if existing_hash(digest):
                duplicate += 1
                continue
            text, pdf_meta = extract_pdf(path)
            title = (pdf_meta.get("title") or path.stem).strip()
            author = (pdf_meta.get("author") or None)
            score = score_document({
                "title": title, "author": author, "published_at": pdf_meta.get("creationDate"),
                "authority_base": 55, "document_type": "user_supplied_pdf",
                "source_category": "user_supplied_research",
            }, text)
            destination_dir = settings.raw_dir / "local-upload"
            destination_dir.mkdir(parents=True, exist_ok=True)
            destination = destination_dir / f"{safe_filename(path.stem)}-{digest[:10]}.pdf"
            if path.resolve() != destination.resolve():
                shutil.copy2(path, destination)
            text_path = settings.extracted_dir / f"{digest}.txt"
            text_path.write_text(text, encoding="utf-8")
            metadata = {
                "ingestion_method": "local_folder_upload", "original_local_path": str(path),
                "source_name": "User supplied local documents", "source_domain": "local-upload",
                "rights_review": "pending_human_review", "pdf_metadata": pdf_meta,
                "authority_warning": "Local documents start with neutral authority until provenance is verified.",
            }
            doc = {
                "id": str(uuid.uuid4()), "source_id": source_id, "title": title,
                "canonical_url": f"local://{quote(path.name)}?sha256={digest}",
                "original_url": f"local://{quote(path.name)}", "author": author,
                "published_at": None, "content_type": "application/pdf", "document_type": "user_supplied_pdf",
                "file_path": str(destination), "text_path": str(text_path), "sha256": digest,
                "extracted_text": text, "abstract": None, "doi": None, "licence_url": None,
                "open_access": False, "status": "scored", "score_total": score["total"],
                "score_band": score["band"], "score_json": score, "metadata": metadata,
                "downloaded_at": datetime.now(timezone.utc),
            }
            insert_or_update_document(doc)
            processed += 1
        except Exception as exc:
            failed += 1
            log.exception("Failed local PDF %s: %s", path, exc)
    return {"found": len(files), "processed": processed, "duplicates": duplicate, "failed": failed}
