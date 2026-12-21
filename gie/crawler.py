from __future__ import annotations
import asyncio
import hashlib
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from multiprocessing import get_context
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse, urlsplit

import httpx
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright, Browser

from .config import get_settings
from .db import upsert_source, insert_or_update_document, existing_hash, get_document_by_url
from .acquisition_queue import enqueue_candidates, claim_jobs, finish_job, queue_stats
from .discovery import Candidate, SourceRegistry, RobotsCache
from .extract import extract_pdf, extract_html, OCRUnavailableError
from .scoring import score_document
from .utils import canonicalize_url, domain_of, safe_filename, sha256_file, normalize_date_value

log = logging.getLogger(__name__)


class DownloadTooLarge(ValueError):
    """Raised when a response exceeds the configured download byte limit."""


def _extract_pdf_worker(path: str) -> tuple[str, dict[str, Any]]:
    """Process-pool entry point; each worker opens its own PyMuPDF document."""
    return extract_pdf(Path(path))


def _safe_metadata_url(url: str) -> str:
    """Remove credentials, query strings and fragments before persisting resolved URLs."""
    parsed = urlsplit(url)
    safe_netloc = parsed.netloc.rsplit("@", 1)[-1]
    return parsed._replace(netloc=safe_netloc, query="", fragment="").geturl()


def _trusted_openalex_handoff(response: httpx.Response) -> bool:
    """Check that an external signed storage URL was handed off by OpenAlex itself."""
    history = response.history
    if len(history) != 1:
        return False
    first = history[0]
    final = urlsplit(str(response.url))
    return (
        domain_of(str(first.url)) == "content.openalex.org"
        and first.status_code in {301, 302, 303, 307, 308}
        and final.scheme.lower() == "https"
        and bool(final.hostname)
        and not final.username
        and not final.password
    )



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
    full_text_url: str | None = None,
) -> bool:
    """Apply source-specific acquisition rules; downloading never approves reuse.

    OpenAlex and Crossref publisher copies require a recognised reuse licence.
    arXiv PDFs are public preprint distribution endpoints, restricted here to
    HTTPS arxiv.org PDF paths. Rights review remains pending for every record.
    """
    if discovery_method == "arxiv_api":
        if allow_unverified:
            return True
        parsed = urlsplit(full_text_url or "")
        return (
            parsed.scheme.lower() == "https"
            and (parsed.hostname or "").lower() in {"arxiv.org", "export.arxiv.org"}
            and parsed.path.startswith("/pdf/")
        )
    if discovery_method in {"openalex_api", "crossref_api"}:
        return _license_is_permissive(license_url) or allow_unverified
    return True

def _metadata_record_can_be_reacquired(candidate: Candidate, allow_unverified: bool = False) -> bool:
    """Return true only when a metadata-only record now has eligible full text."""
    method = candidate.metadata.get("discovery_method")
    has_full_text = (
        bool(candidate.metadata.get("pdf_url"))
        if method == "openalex_api"
        else bool(candidate.metadata.get("pdf_link"))
        if method == "crossref_api"
        else bool(
            urlsplit(candidate.url).scheme.lower() == "https"
            and (urlsplit(candidate.url).hostname or "").lower() in {"arxiv.org", "export.arxiv.org"}
            and urlsplit(candidate.url).path.startswith("/pdf/")
        )
        if method == "arxiv_api"
        else False
    )
    return has_full_text and _may_download_scholarly_full_text(
        method, candidate.licence_url, allow_unverified, candidate.url
    )


class AcquisitionCrawler:
    def __init__(self, source_config: Path):
        self.settings = get_settings()
        self.registry = SourceRegistry(source_config)
        self._last_request: dict[str, float] = {}
        self._domain_locks: dict[str, asyncio.Lock] = {}
        self._browser_lock = asyncio.Lock()
        self._source_ids: dict[str, int] = {}
        self.processed = 0
        self.failed = 0
        self.skipped = 0
        self.metadata_only = 0
        self.duplicates = 0
        self.needs_ocr = 0
        self.already_present = 0
        self.discovered_pdf_links = 0
        self._playwright = None
        self._browser: Browser | None = None
        self._download_semaphore: asyncio.Semaphore | None = None
        self._job_semaphore: asyncio.Semaphore | None = None
        self._extraction_semaphore: asyncio.Semaphore | None = None
        self._pdf_extraction_pool: ProcessPoolExecutor | None = None
        self._html_extraction_pool: ThreadPoolExecutor | None = None

    async def _run_pdf_extraction(self, path: Path) -> tuple[str, dict[str, Any]]:
        """Run PyMuPDF in its own process because MuPDF is not thread-safe."""
        semaphore = self._extraction_semaphore
        pool = self._pdf_extraction_pool
        if semaphore is None or pool is None:
            return extract_pdf(path)
        async with semaphore:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(pool, _extract_pdf_worker, str(path))

    async def _run_html_extraction(self, html: str, url: str) -> tuple[str, dict[str, Any]]:
        """Run HTML parsing outside the asyncio event loop."""
        semaphore = self._extraction_semaphore
        pool = self._html_extraction_pool
        if semaphore is None or pool is None:
            return extract_html(html, url)
        async with semaphore:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(pool, extract_html, html, url)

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

    async def run(self, candidates: list[Candidate], limit: int | None = None) -> dict[str, Any]:
        """Enqueue candidates and process a durable, resumable batch from PostgreSQL."""
        self.processed = 0
        self.failed = 0
        self.skipped = 0
        self.metadata_only = 0
        self.duplicates = 0
        self.needs_ocr = 0
        self.already_present = 0
        self.discovered_pdf_links = 0
        candidate_urls = [canonicalize_url(candidate.url) for candidate in candidates]
        newly_enqueued = enqueue_candidates(candidates)
        batch_limit = max(1, int(limit or self.settings.max_documents_per_run))
        # Non-empty candidate batches are scoped. An empty list is the explicit
        # harvest-worker signal to drain jobs checkpointed by earlier batches.
        jobs = claim_jobs(
            batch_limit,
            canonical_urls=candidate_urls if candidates else None,
        )
        headers = {"User-Agent": self.settings.user_agent}
        timeout = httpx.Timeout(self.settings.request_timeout_seconds)

        async with httpx.AsyncClient(
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
            transport=httpx.AsyncHTTPTransport(retries=3),
        ) as client:
            robots = RobotsCache(client, self.settings.user_agent)
            async with async_playwright() as playwright:
                self._playwright = playwright
                self._browser = None
                try:
                    download_workers = max(1, int(self.settings.acquisition_concurrency))
                    extraction_workers = max(1, min(20, int(self.settings.extraction_concurrency)))
                    self._download_semaphore = asyncio.Semaphore(download_workers)
                    self._job_semaphore = asyncio.Semaphore(download_workers + extraction_workers)
                    self._extraction_semaphore = asyncio.Semaphore(extraction_workers)
                    self._pdf_extraction_pool = ProcessPoolExecutor(
                        max_workers=extraction_workers,
                        mp_context=get_context("spawn"),
                    )
                    self._html_extraction_pool = ThreadPoolExecutor(
                        max_workers=max(1, min(4, extraction_workers)),
                        thread_name_prefix="gie-html-extract",
                    )

                    async def process_job(job: dict[str, Any]) -> None:
                        async with self._job_semaphore:
                            candidate_data = job["candidate"]
                            allowed = set(Candidate.__dataclass_fields__)
                            candidate = Candidate(**{
                                key: value for key, value in candidate_data.items() if key in allowed
                            })
                            error: Exception | None = None
                            try:
                                await self._acquire_one(client, robots, candidate)
                            except Exception as exc:
                                error = exc
                                self.failed += 1
                                safe_error = self._safe_error_message(exc)
                                log.error("Failed candidate %s: %s", candidate.url, safe_error)
                                self._record_candidate_failure(candidate, exc)

                            outcome, retryable, status_code = self._queue_result(candidate, error)
                            if error and retryable:
                                finish_job(
                                    int(job["id"]), error=self._safe_error_message(error),
                                    retryable=True, status_code=status_code,
                                    retry_delay_seconds=self._retry_delay_seconds(error),
                                    lock_token=job["lock_token"],
                                )
                            elif error:
                                finish_job(
                                    int(job["id"]), error=self._safe_error_message(error),
                                    retryable=False, status_code=status_code,
                                    lock_token=job["lock_token"],
                                )
                            else:
                                finish_job(
                                    int(job["id"]), outcome=outcome,
                                    status_code=status_code,
                                    lock_token=job["lock_token"],
                                )

                    try:
                        await asyncio.gather(*(process_job(job) for job in jobs))
                    finally:
                        if self._pdf_extraction_pool is not None:
                            self._pdf_extraction_pool.shutdown(wait=True, cancel_futures=True)
                        if self._html_extraction_pool is not None:
                            self._html_extraction_pool.shutdown(wait=True, cancel_futures=True)
                        self._pdf_extraction_pool = None
                        self._html_extraction_pool = None
                        self._extraction_semaphore = None
                        self._download_semaphore = None
                        self._job_semaphore = None
                finally:
                    if self._browser is not None:
                        await self._browser.close()
                    self._browser = None
                    self._playwright = None

        qstats = queue_stats()
        return {
            "enqueued": newly_enqueued,
            "considered": len(jobs),
            "attempted": len(jobs),
            "already_present": self.already_present,
            "acquired": self.processed,
            "processed": self.processed,
            "metadata_only": self.metadata_only,
            "duplicates": self.duplicates,
            "needs_ocr": self.needs_ocr,
            "failed": self.failed,
            "skipped": self.skipped,
            "discovered_pdf_links": self.discovered_pdf_links,
            "retry_wait": qstats["retry_wait"],
            "permanent_failure": qstats["permanent_failure"],
            "queue": qstats,
        }

    @staticmethod
    def _retryable_exception(error: Exception) -> tuple[bool, int | None]:
        status_code = None
        if isinstance(error, httpx.HTTPStatusError):
            status_code = error.response.status_code
            return status_code in {408, 425, 429, 500, 502, 503, 504}, status_code
        if isinstance(error, (httpx.TimeoutException, httpx.NetworkError,
                              httpx.RemoteProtocolError, TimeoutError, ConnectionError, OSError)):
            return True, status_code
        return False, status_code

    @staticmethod
    def _retry_delay_seconds(error: Exception) -> float | None:
        """Defer OpenAlex daily-credit exhaustion until the next daily allowance."""
        if not isinstance(error, httpx.HTTPStatusError) or error.response.status_code != 429:
            return None
        headers = error.response.headers
        try:
            remaining = int(headers.get("X-RateLimit-Remaining", "-1"))
            required = int(headers.get("X-RateLimit-Credits-Required", "0"))
        except ValueError:
            return None
        return 86400.0 if remaining >= 0 and remaining < required else None

    def _queue_result(
        self, candidate: Candidate, error: Exception | None
    ) -> tuple[str, bool, int | None]:
        existing = get_document_by_url(candidate.canonical_url)
        if error is not None:
            retryable, status_code = self._retryable_exception(error)
            if existing and existing.get("file_path") and Path(existing["file_path"]).is_file():
                return "downloaded_extraction_failed", False, status_code
            return "acquisition_error", retryable, status_code

        if not existing:
            return "skipped", False, None
        status = existing.get("status")
        content_type = existing.get("content_type")
        if status == "duplicate" or content_type == "duplicate_reference":
            return "duplicate", False, None
        if content_type == "metadata_only":
            return "metadata_only", False, None
        if status == "needs_ocr":
            return "needs_ocr", False, None
        if existing.get("file_path") and existing.get("sha256"):
            if status == "failed":
                return "downloaded_extraction_failed", False, None
            return "acquired", False, None
        if status in {"scored", "extracted", "downloaded", "indexed"}:
            return "acquired", False, None
        return "skipped", False, None

    async def _download_to_file(
        self, client: httpx.AsyncClient, url: str, path: Path,
        headers: dict[str, str] | None = None,
    ) -> tuple[httpx.Response, int]:
        """Stream to disk and resume interrupted transfers with HTTP Range requests."""
        path.parent.mkdir(parents=True, exist_ok=True)
        max_bytes = self.settings.max_download_mb * 1024 * 1024
        retryable_statuses = {408, 425, 429, 500, 502, 503, 504}
        last_error: Exception | None = None

        for attempt in range(5):
            offset = path.stat().st_size if path.exists() else 0
            request_headers = {"Range": f"bytes={offset}-"} if offset else {}
            try:
                request_headers.update(headers or {})
                async with client.stream("GET", url, headers=request_headers) as response:
                    if response.status_code == 429:
                        try:
                            remaining = int(response.headers.get("X-RateLimit-Remaining", "-1"))
                            required = int(response.headers.get("X-RateLimit-Credits-Required", "0"))
                        except ValueError:
                            remaining, required = -1, 0
                        if remaining >= 0 and remaining < required:
                            current_size = path.stat().st_size if path.exists() else 0
                            return response, current_size

                    if response.status_code in retryable_statuses and attempt < 4:
                        retry_after = response.headers.get("retry-after")
                        try:
                            delay = float(retry_after) if retry_after else min(2 ** attempt, 20)
                        except ValueError:
                            delay = min(2 ** attempt, 20)
                        log.warning("HTTP %s for %s; retrying in %.1fs", response.status_code, url, delay)
                        await asyncio.sleep(max(0.0, delay))
                        continue

                    if response.status_code == 416 and offset:
                        path.unlink(missing_ok=True)
                        continue

                    if response.status_code in {401, 402, 403, 404, 410, 451} or response.is_error:
                        current_size = path.stat().st_size if path.exists() else 0
                        return response, current_size

                    resume = False
                    if offset and response.status_code == 206:
                        content_range = response.headers.get("content-range", "")
                        if not content_range.startswith(f"bytes {offset}-"):
                            path.unlink(missing_ok=True)
                            continue
                        resume = True

                    base_size = offset if resume else 0
                    mode = "ab" if resume else "wb"
                    declared_length = response.headers.get("content-length")
                    if declared_length:
                        try:
                            expected = base_size + int(declared_length)
                        except ValueError:
                            expected = None
                        if expected is not None and expected > max_bytes:
                            path.unlink(missing_ok=True)
                            raise DownloadTooLarge(
                                f"Content-Length exceeds configured limit ({max_bytes} bytes)"
                            )

                    total = base_size
                    try:
                        with path.open(mode) as handle:
                            async for chunk in response.aiter_bytes():
                                total += len(chunk)
                                if total > max_bytes:
                                    raise DownloadTooLarge(
                                        f"Stream exceeded configured limit ({max_bytes} bytes)"
                                    )
                                handle.write(chunk)
                    except DownloadTooLarge:
                        path.unlink(missing_ok=True)
                        raise
                    return response, total
            except httpx.RequestError as exc:
                last_error = exc
                if attempt == 4:
                    raise
                await asyncio.sleep(min(2 ** attempt, 20))

        if last_error:
            raise last_error
        raise RuntimeError(f"Download did not complete: {url}")

    async def _ensure_browser(self) -> Browser:
        """Launch Chromium once even when several HTML jobs arrive concurrently."""
        async with self._browser_lock:
            if self._browser is None:
                if self._playwright is None:
                    raise RuntimeError("Playwright context is not active")
                self._browser = await self._playwright.chromium.launch(
                    headless=self.settings.playwright_headless
                )
            return self._browser

    @staticmethod
    def _safe_error_message(error: Exception) -> str:
        message = str(error)

        def clean_url(match: re.Match[str]) -> str:
            raw_url = match.group(0)
            trailing = ""
            while raw_url and raw_url[-1] in ".,;:)]}":
                trailing = raw_url[-1] + trailing
                raw_url = raw_url[:-1]
            return _safe_metadata_url(raw_url) + trailing

        message = re.sub(r"https?://[^\s'\"<>]+", clean_url, message)
        message = re.sub(r"(?i)(api_key=)[^&\s]+", r"\1[REDACTED]", message)
        return message[:1500]

    def _record_candidate_failure(self, candidate: Candidate, error: Exception) -> None:
        """Persist transient acquisition failures so they can be retried on the next run."""
        safe_error = self._safe_error_message(error)
        try:
            canonical = canonicalize_url(candidate.url)
            existing = get_document_by_url(canonical)
            metadata = dict(existing.get("metadata") or {}) if existing else {}
            metadata.update(candidate.metadata or {})
            metadata.update({
                "source_name": candidate.source_name,
                "source_domain": candidate.source_domain,
                "source_category": candidate.source_category,
                "trust_tier": candidate.trust_tier,
                "rights_review": "pending_human_review",
                "last_acquisition_error": safe_error,
                "last_acquisition_attempt_at": datetime.now(timezone.utc).isoformat(),
            })
            record = {
                "id": str(existing["id"]) if existing else str(uuid.uuid4()),
                "source_id": self._source_id(candidate),
                "title": candidate.title or "Acquisition failed",
                "canonical_url": canonical,
                "original_url": candidate.url,
                "author": candidate.author,
                "published_at": normalize_date_value(candidate.published_at),
                "content_type": existing.get("content_type") if existing else "unknown",
                "document_type": candidate.document_type,
                "file_path": existing.get("file_path") if existing else None,
                "text_path": existing.get("text_path") if existing else None,
                "sha256": existing.get("sha256") if existing else None,
                "extracted_text": existing.get("extracted_text") if existing else None,
                "abstract": candidate.abstract,
                "doi": candidate.doi,
                "licence_url": candidate.licence_url,
                "open_access": candidate.open_access,
                "status": "failed",
                "score_total": existing.get("score_total") if existing else None,
                "score_band": "failed",
                "score_json": {"acquisition_error": safe_error},
                "metadata": metadata,
                "downloaded_at": existing.get("downloaded_at") if existing else None,
            }
            insert_or_update_document(record)
        except Exception:
            log.exception("Could not persist acquisition failure for %s", candidate.url)


    async def _polite_wait(self, domain: str) -> None:
        lock = self._domain_locks.setdefault(domain, asyncio.Lock())
        async with lock:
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
        self.metadata_only += 1
        log.info("Stored metadata-only record: %s", (c.title or "Untitled")[:100])

    def _store_duplicate_reference(
        self, candidate: Candidate, source_id: int | None, canonical: str,
        duplicate: dict[str, Any], sha256: str,
    ) -> None:
        """Keep a provenance record for an alternate URL without storing the same bytes twice."""
        score = score_document({
            "title": candidate.title, "abstract": candidate.abstract or "",
            "author": candidate.author, "published_at": candidate.published_at,
            "doi": candidate.doi, "authority_base": candidate.authority_base,
            "document_type": candidate.document_type,
            "source_category": candidate.source_category,
        }, candidate.abstract or "")
        metadata = dict(candidate.metadata or {})
        metadata.update({
            "source_name": candidate.source_name,
            "source_domain": candidate.source_domain,
            "source_category": candidate.source_category,
            "trust_tier": candidate.trust_tier,
            "rights_review": "pending_human_review",
            "duplicate_of": duplicate.get("canonical_url"),
            "duplicate_document_id": str(duplicate.get("id")),
            "duplicate_sha256": sha256,
            "duplicate_type": "exact_content",
        })
        insert_or_update_document({
            "id": str(uuid.uuid4()), "source_id": source_id,
            "title": candidate.title or "Duplicate document reference",
            "canonical_url": canonical, "original_url": candidate.url,
            "author": candidate.author, "published_at": normalize_date_value(candidate.published_at),
            "content_type": "duplicate_reference", "document_type": candidate.document_type,
            "file_path": None, "text_path": None, "sha256": None,
            "extracted_text": None, "abstract": candidate.abstract, "doi": candidate.doi,
            "licence_url": candidate.licence_url, "open_access": candidate.open_access,
            "status": "duplicate", "score_total": score["total"], "score_band": score["band"],
            "score_json": score, "metadata": metadata, "downloaded_at": None,
        })
        self.duplicates += 1

    @staticmethod
    def _linked_pdf_candidates(html: str, base_url: str, parent: Candidate) -> list[Candidate]:
        """Extract obvious same-source PDF links from a publicly retrieved article page."""
        soup = BeautifulSoup(html, "html.parser")
        allowed_domain = (parent.source_domain or domain_of(base_url)).lower().removeprefix("www.")
        seen: set[str] = set()
        results: list[Candidate] = []
        for anchor in soup.find_all("a", href=True):
            link = urljoin(base_url, str(anchor.get("href") or "").strip())
            parsed = urlsplit(link)
            host = (parsed.hostname or "").lower().removeprefix("www.")
            if parsed.scheme not in {"http", "https"}:
                continue
            if not parsed.path.lower().endswith(".pdf"):
                continue
            if not (host == allowed_domain or host.endswith("." + allowed_domain)):
                continue
            canonical = canonicalize_url(link)
            if canonical in seen or canonical == parent.canonical_url:
                continue
            seen.add(canonical)
            anchor_text = " ".join(anchor.stripped_strings).strip()
            title = parent.title or anchor_text or "Linked research PDF"
            results.append(Candidate(
                url=link,
                title=title,
                source_name=parent.source_name,
                source_domain=allowed_domain,
                source_category=parent.source_category,
                authority_base=parent.authority_base,
                trust_tier=parent.trust_tier,
                author=parent.author,
                published_at=parent.published_at,
                document_type=parent.document_type,
                metadata={
                    "discovery_method": "linked_pdf",
                    "parent_url": base_url,
                    "parent_title": parent.title,
                    "pdf_link_text": anchor_text,
                },
            ))
            if len(results) >= 25:
                break
        return results

    async def _acquire_one(self, client: httpx.AsyncClient, robots: RobotsCache, c: Candidate) -> None:
        url = c.url
        if urlparse(url).scheme not in {"http", "https"}:
            self.skipped += 1
            log.warning("Unsupported URL scheme; only public HTTP(S) URLs are fetched: %s", url)
            return
        domain = domain_of(url)
        canonical = canonicalize_url(url)
        existing_record = get_document_by_url(canonical)
        document_id = str(existing_record["id"]) if existing_record else str(uuid.uuid4())
        # Completed full-text records are idempotently skipped. Metadata-only records
        # are reconsidered only when a licensed full-text URL has become available.
        if existing_record and existing_record.get("status") in {"indexed", "duplicate"}:
            self.already_present += 1
            self.skipped += 1
            log.info("Already acquired; resumable skip: %s", canonical)
            return
        if existing_record and existing_record.get("status") == "scored":
            if existing_record.get("content_type") != "metadata_only" or not _metadata_record_can_be_reacquired(
                c, self.settings.allow_unverified_license_downloads
            ):
                self.already_present += 1
                self.skipped += 1
                log.info("Already reviewed as metadata-only or fully acquired; skip: %s", canonical)
                return
        source_id = self._source_id(c)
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
            c.url,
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
        domain_dir = self.settings.raw_dir / safe_filename(c.source_domain)
        domain_dir.mkdir(parents=True, exist_ok=True)
        partial_name = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24] + ".part"
        temporary_path = domain_dir / ".partial" / partial_name
        download_headers = None
        if c.metadata.get("content_api_download") and self.settings.openalex_api_key:
            download_headers = {
                "Authorization": f"Bearer {self.settings.openalex_api_key}"
            }
        try:
            if self._download_semaphore is None:
                await self._polite_wait(domain)
                response, downloaded_size = await self._download_to_file(
                    client, url, temporary_path, headers=download_headers
                )
            else:
                async with self._download_semaphore:
                    await self._polite_wait(domain)
                    response, downloaded_size = await self._download_to_file(
                        client, url, temporary_path, headers=download_headers
                    )
        except DownloadTooLarge as exc:
            self.skipped += 1
            log.warning("Download size limit reached; skipping %s: %s", url, exc)
            return

        if response.status_code in (401, 402, 403, 404, 410, 451):
            temporary_path.unlink(missing_ok=True)
            self.skipped += 1
            log.info("HTTP %s; not retrying or bypassing access controls: %s", response.status_code, url)
            return
        response.raise_for_status()
        response_url = str(response.url)
        final_url = _safe_metadata_url(response_url)
        final_domain = domain_of(response_url)
        allowed_redirect = final_domain == domain or final_domain.endswith("." + domain)
        if c.metadata.get("discovered_by") == "OpenAlex":
            allowed_redirect = allowed_redirect or final_domain == "openalex.org" or final_domain.endswith(".openalex.org")
        if c.metadata.get("content_api_download"):
            allowed_redirect = allowed_redirect or _trusted_openalex_handoff(response)
        if not allowed_redirect:
            temporary_path.unlink(missing_ok=True)
            self.skipped += 1
            log.warning("Cross-domain redirect rejected: %s -> %s", url, final_url)
            return
        content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
        title = c.title or ""
        abstract = c.abstract or ""
        author = c.author
        published_at = normalize_date_value(c.published_at)
        with temporary_path.open("rb") as handle:
            signature = handle.read(1024)
        signature_lower = signature.lstrip()[:32].lower()
        is_pdf = b"%PDF-" in signature[:1024]
        looks_html = (
            content_type in {"text/html", "application/xhtml+xml"}
            or signature_lower.startswith(b"<!doctype html")
            or signature_lower.startswith(b"<html")
            or signature_lower.startswith(b"<head")
        )
        if is_pdf:
            looks_html = False
        if not is_pdf and not looks_html:
            temporary_path.unlink(missing_ok=True)
            self.skipped += 1
            log.warning("Invalid PDF or unsupported content type %s: %s", content_type or "unknown", url)
            return
        raw = temporary_path.read_bytes() if looks_html else b""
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
            "acquired_at": datetime.now(timezone.utc).isoformat(),
            "bytes_downloaded": downloaded_size,
            "resumable_download": True,
        })

        if is_pdf:
            content_type = "application/pdf"
        ext = ".pdf" if is_pdf else ".html"
        file_path = domain_dir / f"{safe_filename(title or Path(urlparse(final_url).path).stem)}-{uuid.uuid4().hex[:8]}{ext}"
        digest = sha256_file(temporary_path)
        duplicate = existing_hash(digest)
        if duplicate and duplicate.get("canonical_url") != canonical:
            temporary_path.unlink(missing_ok=True)
            self._store_duplicate_reference(c, source_id, canonical, duplicate, digest)
            self.skipped += 1
            log.info("Exact duplicate content: %s matches %s", url, duplicate["canonical_url"])
            return
        if duplicate and duplicate.get("canonical_url") == canonical:
            # This is the same previously failed/needs_ocr record being retried, not a second document.
            previous_file = Path(existing_record["file_path"]) if existing_record and existing_record.get("file_path") else None
            if previous_file and previous_file != file_path:
                previous_file.unlink(missing_ok=True)

        temporary_path.replace(file_path)
        if is_pdf:
            try:
                text, pdf_meta = await self._run_pdf_extraction(file_path)
            except Exception as exc:
                failure_status = (
                    "needs_ocr"
                    if isinstance(exc, OCRUnavailableError)
                    or "scanned" in str(exc).lower()
                    or "selectable" in str(exc).lower()
                    or "ocr" in str(exc).lower()
                    else "failed"
                )
                metadata["extraction_error"] = self._safe_error_message(exc)
                metadata["extraction"] = getattr(exc, "extraction_metadata", {})
                metadata["acquisition_stage"] = "pdf_extraction"
                metadata["pdf_validation"] = (
                    "passed" if isinstance(exc, OCRUnavailableError) else "failed"
                )
                failure_doc = {
                    "id": document_id, "source_id": source_id, "title": title or Path(final_url).stem or "Unextractable PDF",
                    "canonical_url": canonical, "original_url": url, "author": author,
                    "published_at": published_at, "content_type": "application/pdf", "document_type": c.document_type,
                    "file_path": str(file_path), "text_path": None, "sha256": digest,
                    "extracted_text": None, "abstract": abstract, "doi": c.doi,
                    "licence_url": c.licence_url, "open_access": c.open_access,
                    "status": failure_status, "score_total": None, "score_band": failure_status,
                    "score_json": {"error": self._safe_error_message(exc)}, "metadata": metadata, "downloaded_at": datetime.now(timezone.utc),
                }
                insert_or_update_document(failure_doc)
                if failure_status == "needs_ocr":
                    self.needs_ocr += 1
                else:
                    self.failed += 1
                log.warning("Stored %s record for %s: %s", failure_status, url, self._safe_error_message(exc))
                return
            title = title or str(pdf_meta.get("title") or file_path.stem)
            author = author or pdf_meta.get("author")
            metadata["pdf_metadata"] = {
                k: v for k, v in pdf_meta.items() if v and k != "_extraction"
            }
            metadata["extraction"] = pdf_meta.get("_extraction", {})
            metadata["pdf_validation"] = "passed"
            content_type = "application/pdf"
            metadata["extraction_type"] = metadata["extraction"].get("method", "pymupdf")
        else:
            html = raw.decode(response.encoding or "utf-8", errors="replace")
            # Render only the candidate URL in a browser; no click automation or access-control bypass.
            if len(re.sub(r"<[^>]+>", "", html)) < 500 or "javascript" in html[:3000].lower():
                browser = await self._ensure_browser()
                page = await browser.new_page(user_agent=self.settings.user_agent)
                try:
                    try:
                        await page.goto(response_url, wait_until="domcontentloaded", timeout=self.settings.request_timeout_seconds * 1000)
                        rendered_domain = domain_of(page.url)
                        rendered_allowed = rendered_domain == final_domain or rendered_domain.endswith("." + final_domain)
                        if c.metadata.get("discovered_by") == "OpenAlex":
                            rendered_allowed = rendered_allowed or rendered_domain == "openalex.org" or rendered_domain.endswith(".openalex.org")
                        if not rendered_allowed:
                            raise ValueError(f"Playwright redirected to an unapproved domain: {page.url}")
                        await page.wait_for_timeout(700)
                        html = await page.content()
                        metadata["rendered_with_playwright"] = True
                    except Exception as render_error:
                        metadata["playwright_render_error"] = str(render_error)[:1000]
                        log.warning("Browser rendering failed for %s; retaining original HTML: %s", final_url, render_error)
                finally:
                    await page.close()
            linked_candidates = self._linked_pdf_candidates(html, final_url, c)
            if linked_candidates:
                self.discovered_pdf_links += enqueue_candidates(linked_candidates)
            try:
                text, html_meta = await self._run_html_extraction(html, final_url)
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
            if html_meta.get("title_source") == "h1" and html_meta.get("title"):
                title = html_meta["title"]
            else:
                title = title or html_meta.get("title") or urlparse(final_url).path.rsplit("/", 1)[-1]
            content_type = "text/html"
            metadata["extraction_type"] = "trafilatura_beautifulsoup"
            metadata["extraction"] = {
                "method": "trafilatura_beautifulsoup",
                "complete": len(text.strip()) >= 300,
                "character_count": len(text),
                "word_count": len(text.split()),
                "title_source": html_meta.get("title_source"),
                "ocr_page_count": 0,
                "ocr_pages": [],
            }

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
