from __future__ import annotations
import asyncio
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlsplit

import httpx
from playwright.async_api import async_playwright, Browser

from .config import get_settings
from .db import upsert_source, insert_or_update_document, existing_hash, get_document_by_url
from .discovery import Candidate, SourceRegistry, RobotsCache
from .extract import extract_pdf, extract_html
from .scoring import score_document
from .utils import canonicalize_url, domain_of, safe_filename, sha256_file, normalize_date_value

log = logging.getLogger(__name__)


class DownloadTooLarge(ValueError):
    """Raised when a response exceeds the configured download byte limit."""


def _license_is_permissive(license_url: str | None) -> bool:
    """Recognise only canonical CC BY, BY-SA and CC0 licence URLs.

    This is an acquisition allowlist, not a legal rights approval. Every acquired
    record remains pending human rights review before indexing.
    """
    if not license_url:
        return False
    try:
        parsed = urlsplit(license_url.strip())
    except ValueError:
        return False
    if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != "creativecommons.org":
        return False

    path = parsed.path.rstrip("/")
    allowed_path = re.fullmatch(
        r"/licenses/(?:by|by-sa)/(?:1\.0|2\.0|2\.5|3\.0|4\.0)(?:/legalcode)?",
        path,
    )
    cc0_path = re.fullmatch(
        r"/publicdomain/zero/1\.0(?:/legalcode)?|/licenses/zero/1\.0(?:/legalcode)?",
        path,
    )
    return bool(allowed_path or cc0_path)


def _may_download_scholarly_full_text(
    discovery_method: str | None,
    license_url: str | None,
    allow_unverified: bool = False,
) -> bool:
    """Require a recognised reuse licence for API-discovered scholarly full text.

    The explicit override permits acquisition only; it never approves indexing
    or removes the mandatory human rights review.
    """
    if discovery_method in {"openalex_api", "crossref_api"}:
        return _license_is_permissive(license_url) or allow_unverified
    return True


class AcquisitionCrawler:
    def __init__(self, source_config: Path):
        self.settings = get_settings()
        self.registry = SourceRegistry(source_config)
        self._last_request: dict[str, float] = {}
        self._source_ids: dict[str, int] = {}
        self.processed = 0
        self.failed = 0
        self.skipped = 0

    def _source_id(self, candidate: Candidate) -> int | None:
        if candidate.source_domain in self._source_ids:
            return self._source_ids[candidate.source_domain]
        source = self.registry.source_for_domain(candidate.source_domain)
        if not source:
            source = {
                "name": candidate.source_name, "base_url": f"https://{candidate.source_domain}",
                "domain": candidate.source_domain, "category": candidate.source_category,
                "trust_tier": candidate.trust_tier, "authority_base": candidate.authority_base,
                "access_mode": "api", "notes": "Discovered through scholarly API.",
            }
        source_id = upsert_source({
            "name": source.get("name", candidate.source_name),
            "base_url": source.get("base_url", f"https://{candidate.source_domain}"),
            "domain": source.get("domain", candidate.source_domain),
            "category": source.get("category", candidate.source_category),
            "trust_tier": source.get("trust_tier", candidate.trust_tier),
            "authority_base": float(source.get("authority_base", candidate.authority_base)),
            "access_mode": source.get("access_mode", "api"),
            "notes": source.get("notes", ""),
        })
        self._source_ids[candidate.source_domain] = source_id
        return source_id

    async def run(self, candidates: list[Candidate], limit: int | None = None) -> dict[str, int]:
        headers = {"User-Agent": self.settings.user_agent}
        timeout = httpx.Timeout(self.settings.request_timeout_seconds)
        async with httpx.AsyncClient(headers=headers, timeout=timeout, follow_redirects=True, transport=httpx.AsyncHTTPTransport(retries=3)) as client:
            robots = RobotsCache(client, self.settings.user_agent)
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=self.settings.playwright_headless)
                try:
                    count = 0
                    for candidate in candidates:
                        if limit is not None and count >= limit:
                            break
                        count += 1
                        try:
                            await self._acquire_one(client, browser, robots, candidate)
                        except Exception as exc:
                            self.failed += 1
                            log.exception("Failed candidate %s: %s", candidate.url, exc)
                    return {"processed": self.processed, "failed": self.failed, "skipped": self.skipped, "considered": count}
                finally:
                    await browser.close()

    async def _polite_wait(self, domain: str) -> None:
        loop = asyncio.get_running_loop()
        now = loop.time()
        last = self._last_request.get(domain, 0.0)
        wait = self.settings.per_domain_delay_seconds - (now - last)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request[domain] = loop.time()

    async def _get_with_retries(
        self, client: httpx.AsyncClient, url: str
    ) -> tuple[httpx.Response, bytes]:
        """Fetch a response incrementally and enforce the byte limit while streaming."""
        last_error: Exception | None = None
        max_bytes = self.settings.max_download_mb * 1024 * 1024
        retryable_statuses = {429, 500, 502, 503, 504}
        skip_body_statuses = {401, 403, 404, 410, 451}

        for attempt in range(5):
            try:
                retry_wait: float | None = None
                async with client.stream("GET", url) as response:
                    if response.status_code in retryable_statuses and attempt < 4:
                        retry_after = response.headers.get("retry-after")
                        try:
                            retry_wait = float(retry_after) if retry_after else min(2 ** attempt, 20)
                        except ValueError:
                            retry_wait = min(2 ** attempt, 20)
                    elif response.status_code in skip_body_statuses or response.is_error:
                        return response, b""
                    else:
                        content_length = response.headers.get("content-length")
                        if content_length:
                            try:
                                declared_bytes = int(content_length)
                            except ValueError:
                                declared_bytes = None
                            if declared_bytes is not None and declared_bytes > max_bytes:
                                raise DownloadTooLarge(
                                    f"Content-Length exceeds configured limit ({max_bytes} bytes)"
                                )

                        body: list[bytes] = []
                        total_bytes = 0
                        async for chunk in response.aiter_bytes():
                            total_bytes += len(chunk)
                            if total_bytes > max_bytes:
                                raise DownloadTooLarge(
                                    f"Stream exceeded configured limit ({max_bytes} bytes)"
                                )
                            body.append(chunk)
                        return response, b"".join(body)

                if retry_wait is not None:
                    log.warning(
                        "HTTP %s for %s; retrying after %.1fs",
                        response.status_code, url, retry_wait
                    )
                    await asyncio.sleep(retry_wait)
                    continue
                return response, b""
            except httpx.RequestError as exc:
                last_error = exc
                if attempt == 4:
                    raise
                await asyncio.sleep(min(2 ** attempt, 20))

        if last_error:
            raise last_error
        raise RuntimeError(f"Request failed without a response: {url}")

    def _store_metadata_only(self, c: Candidate, source_id: int | None, canonical: str) -> None:
        abstract = c.abstract or ""
        score = score_document({
            "title": c.title, "abstract": abstract, "author": c.author,
            "published_at": c.published_at, "doi": c.doi,
            "authority_base": c.authority_base, "document_type": c.document_type,
            "source_category": c.source_category,
        }, abstract)
        metadata = dict(c.metadata)
        metadata.update({"metadata_only": True, "full_text_available": False,
                         "rights_review": "pending_human_review", "source_name": c.source_name,
                         "source_domain": c.source_domain, "source_category": c.source_category,
                         "trust_tier": c.trust_tier})
        record = {
            "id": str(uuid.uuid4()), "source_id": source_id,
            "title": c.title or "Untitled metadata record", "canonical_url": canonical,
            "original_url": c.url, "author": c.author, "published_at": normalize_date_value(c.published_at),
            "content_type": "metadata_only", "document_type": c.document_type,
            "file_path": None, "text_path": None, "sha256": None,
            "extracted_text": ("TITLE: " + (c.title or "") + "\nABSTRACT: " + abstract).strip() or None,
            "abstract": abstract, "doi": c.doi, "licence_url": c.licence_url,
            "open_access": c.open_access, "status": "scored",
            "score_total": score["total"], "score_band": score["band"], "score_json": score,
            "metadata": metadata, "downloaded_at": None,
        }
        insert_or_update_document(record)
        log.info("Stored metadata-only record: %s", c.title[:100])

    async def _acquire_one(self, client: httpx.AsyncClient, browser: Browser, robots: RobotsCache, c: Candidate) -> None:
        url = c.url
        if urlparse(url).scheme not in {"http", "https"}:
            self.skipped += 1
            log.warning("Unsupported URL scheme; only public HTTP(S) URLs are fetched: %s", url)
            return
        domain = domain_of(url)
        source_id = self._source_id(c)
        canonical = canonicalize_url(url)
        document_id = str(uuid.uuid4())
        existing_record = get_document_by_url(canonical)
        if existing_record and existing_record.get("status") in {"scored", "indexed", "needs_ocr", "metadata_only"}:
            self.skipped += 1
            log.info("Already present; resumable skip: %s", canonical)
            return
        # DOI/landing-page records without an explicit full-text URL are retained as metadata only.
        if c.metadata.get("discovery_method") == "openalex_api" and not c.metadata.get("pdf_url"):
            self._store_metadata_only(c, source_id, canonical)
            self.skipped += 1
            return
        if c.metadata.get("discovery_method") == "crossref_api" and not c.metadata.get("pdf_link"):
            self._store_metadata_only(c, source_id, canonical)
            self.skipped += 1
            return
        # API-discovered scholarly full text requires a recognisable reuse licence by default.
        # Open-access status alone is not a licence. The override permits acquisition only;
        # every document still remains pending human rights review before indexing.
        discovery_method = c.metadata.get("discovery_method")
        if not _may_download_scholarly_full_text(
            discovery_method,
            c.licence_url,
            self.settings.allow_unverified_license_downloads,
        ):
            self._store_metadata_only(c, source_id, canonical)
            self.skipped += 1
            log.info("No verified permissive licence; retaining metadata only: %s", canonical)
            return
        # Seed discovery and API metadata are persisted only from publicly accessible URLs.
        if self.settings.respect_robots_txt and urlparse(url).scheme in {"http", "https"}:
            if not await robots.allowed(url):
                self.skipped += 1
                log.info("Robots disallowed: %s", url)
                return
        await self._polite_wait(domain)
        try:
            response, raw = await self._get_with_retries(client, url)
        except DownloadTooLarge as exc:
            self.skipped += 1
            log.warning("Download size limit reached; skipping %s: %s", url, exc)
            return
        if response.status_code in (401, 403, 404, 410, 451):
            self.skipped += 1
            log.info("HTTP %s; skipping %s", response.status_code, url)
            return
        response.raise_for_status()
        final_url = str(response.url)
        final_domain = domain_of(final_url)
        allowed_redirect = final_domain == domain or final_domain.endswith("." + domain)
        if c.metadata.get("discovered_by") == "OpenAlex":
            allowed_redirect = allowed_redirect or final_domain == "openalex.org" or final_domain.endswith(".openalex.org")
        if not allowed_redirect:
            self.skipped += 1
            log.warning("Cross-domain redirect rejected: %s -> %s", url, final_url)
            return
        content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
        title = c.title or ""
        abstract = c.abstract or ""
        author = c.author
        published_at = normalize_date_value(c.published_at)
        metadata: dict[str, Any] = dict(c.metadata)
        metadata.update({
            "final_url": final_url,
            "http_status": response.status_code,
            "content_type_header": content_type,
            "last_modified": response.headers.get("last-modified"),
            "etag": response.headers.get("etag"),
            "discovered_url": c.url,
            "source_name": c.source_name,
            "source_domain": c.source_domain,
            "source_category": c.source_category,
            "trust_tier": c.trust_tier,
            "authority_base": c.authority_base,
        })

        is_pdf = raw[:5] == b"%PDF-" or "application/pdf" in content_type or final_url.lower().endswith(".pdf")
        domain_dir = self.settings.raw_dir / safe_filename(c.source_domain)
        domain_dir.mkdir(parents=True, exist_ok=True)
        ext = ".pdf" if is_pdf else ".html"
        file_path = domain_dir / f"{safe_filename(title or Path(urlparse(final_url).path).stem)}-{uuid.uuid4().hex[:8]}{ext}"
        file_path.write_bytes(raw)
        digest = sha256_file(file_path)
        duplicate = existing_hash(digest)
        if duplicate:
            file_path.unlink(missing_ok=True)
            self.skipped += 1
            log.info("Exact duplicate content: %s matches %s", url, duplicate["canonical_url"])
            return

        if is_pdf:
            try:
                text, pdf_meta = extract_pdf(file_path)
            except Exception as exc:
                failure_status = "needs_ocr" if "scanned" in str(exc).lower() or "selectable text" in str(exc).lower() else "failed"
                metadata["extraction_error"] = str(exc)
                failure_doc = {
                    "id": document_id, "source_id": source_id, "title": title or Path(final_url).stem or "Unextractable PDF",
                    "canonical_url": canonical, "original_url": url, "author": author,
                    "published_at": published_at, "content_type": "application/pdf", "document_type": c.document_type,
                    "file_path": str(file_path), "text_path": None, "sha256": digest,
                    "extracted_text": None, "abstract": abstract, "doi": c.doi,
                    "licence_url": c.licence_url, "open_access": c.open_access,
                    "status": failure_status, "score_total": None, "score_band": failure_status,
                    "score_json": {"error": str(exc)}, "metadata": metadata, "downloaded_at": datetime.now(timezone.utc),
                }
                insert_or_update_document(failure_doc)
                self.failed += 1
                log.warning("Stored %s record for %s: %s", failure_status, url, exc)
                return
            title = title or str(pdf_meta.get("title") or file_path.stem)
            author = author or pdf_meta.get("author")
            metadata["pdf_metadata"] = {k: v for k, v in pdf_meta.items() if v}
            content_type = "application/pdf"
            metadata["extraction_type"] = "pymupdf"
        else:
            html = raw.decode(response.encoding or "utf-8", errors="replace")
            # Render only the candidate URL in a browser; no click automation or access-control bypass.
            if len(re.sub(r"<[^>]+>", "", html)) < 500 or "javascript" in html[:3000].lower():
                page = await browser.new_page(user_agent=self.settings.user_agent)
                try:
                    await page.goto(final_url, wait_until="domcontentloaded", timeout=self.settings.request_timeout_seconds * 1000)
                    rendered_domain = domain_of(page.url)
                    rendered_allowed = rendered_domain == final_domain or rendered_domain.endswith("." + final_domain)
                    if c.metadata.get("discovered_by") == "OpenAlex":
                        rendered_allowed = rendered_allowed or rendered_domain == "openalex.org" or rendered_domain.endswith(".openalex.org")
                    if not rendered_allowed:
                        raise ValueError(f"Playwright redirected to an unapproved domain: {page.url}")
                    await page.wait_for_timeout(700)
                    html = await page.content()
                finally:
                    await page.close()
                metadata["rendered_with_playwright"] = True
            try:
                text, html_meta = extract_html(html, final_url)
            except Exception as exc:
                metadata["extraction_error"] = str(exc)
                failure_doc = {
                    "id": document_id, "source_id": source_id, "title": title or Path(urlparse(final_url).path).stem or "Unextractable article",
                    "canonical_url": canonical, "original_url": url, "author": author,
                    "published_at": published_at, "content_type": content_type or "text/html", "document_type": c.document_type,
                    "file_path": str(file_path), "text_path": None, "sha256": digest,
                    "extracted_text": None, "abstract": abstract, "doi": c.doi,
                    "licence_url": c.licence_url, "open_access": c.open_access,
                    "status": "failed", "score_total": None, "score_band": "failed",
                    "score_json": {"error": str(exc)}, "metadata": metadata, "downloaded_at": datetime.now(timezone.utc),
                }
                insert_or_update_document(failure_doc)
                self.failed += 1
                log.warning("Stored failed article extraction for %s: %s", url, exc)
                return
            title = title or html_meta.get("title") or urlparse(final_url).path.rsplit("/", 1)[-1]
            author = author or html_meta.get("author")
            published_at = published_at or html_meta.get("published_at")
            abstract = abstract or html_meta.get("description")
            metadata["html_metadata"] = html_meta
            content_type = "text/html"
            metadata["extraction_type"] = "trafilatura_beautifulsoup"

        published_at = normalize_date_value(published_at)
        # Open-access status is recorded as evidence, not an absolute legal conclusion.
        metadata["rights_review"] = "pending_human_review"
        metadata["open_access_claim"] = c.open_access
        metadata["license_is_permissive_heuristic"] = _license_is_permissive(c.licence_url)

        if published_at and len(str(published_at)) > 10:
            published_at = str(published_at)[:10]
        score_meta = {
            "title": title, "abstract": abstract, "author": author, "published_at": published_at,
            "doi": c.doi, "authority_base": c.authority_base, "document_type": c.document_type,
            "source_category": c.source_category,
        }
        score = score_document(score_meta, text)
        text_path = self.settings.extracted_dir / f"{digest}.txt"
        text_path.write_text(text, encoding="utf-8")

        doc = {
            "id": document_id, "source_id": source_id, "title": title or "Untitled document",
            "canonical_url": canonical, "original_url": url, "author": author,
            "published_at": published_at, "content_type": content_type, "document_type": c.document_type,
            "file_path": str(file_path), "text_path": str(text_path), "sha256": digest,
            "extracted_text": text, "abstract": abstract, "doi": c.doi,
            "licence_url": c.licence_url, "open_access": c.open_access,
            "status": "scored", "score_total": score["total"], "score_band": score["band"],
            "score_json": score, "metadata": metadata, "downloaded_at": datetime.now(timezone.utc),
        }
        insert_or_update_document(doc)
        self.processed += 1
        log.info("Acquired %.1f | %s", score["total"], title[:120])
