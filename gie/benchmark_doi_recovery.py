"""Targeted, licence-gated recovery for DOI references in the XAU/USD benchmark.

The resolver queries OpenAlex first and Crossref as a metadata fallback. It
selects a PDF only where an explicit CC BY, CC BY-SA or CC0 licence is recorded
against a public repository location. Everything else becomes bibliographic
metadata only; this module does not bypass a publisher paywall or access control.

Default mode writes a candidate JSONL/report without touching the database.
Use --acquire to pass those candidates through the normal robots-aware crawler.
Even acquired full text remains pending rights review until a reviewer records
the publisher licence evidence.
"""
from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import get_settings
from .discovery import Candidate, normalize_openalex_license
from .evaluation import normalize_doi
from .rights import is_supported_open_license_url
from .utils import domain_of

log = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = PROJECT_ROOT / "data" / "evaluation" / "xauusd_rag_eval.jsonl"
DEFAULT_CANDIDATES = Path("data/reports/benchmark_doi_recovery_candidates.jsonl")
DEFAULT_REPORT = Path("data/reports/benchmark_doi_recovery.json")


def is_supported_open_license(value: str | None) -> bool:
    """Public wrapper around the shared, strict rights-policy allowlist."""
    return is_supported_open_license_url(value)

def reconstruct_abstract(inverted_index: dict[str, list[int]] | None) -> str:
    if not isinstance(inverted_index, dict):
        return ""
    tokens: list[str] = []
    for word, positions in inverted_index.items():
        if not isinstance(positions, list):
            continue
        for position in positions:
            if isinstance(position, int) and position >= 0:
                while len(tokens) <= position:
                    tokens.append("")
                tokens[position] = word
    return " ".join(token for token in tokens if token)


def _openalex_location(work: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    locations = [
        work.get("best_oa_location") or {},
        work.get("primary_location") or {},
        *(work.get("locations") or []),
    ]
    seen: set[str] = set()
    for location in locations:
        if not isinstance(location, dict):
            continue
        pdf_url = location.get("pdf_url")
        if (
            not pdf_url
            or not str(pdf_url).lower().startswith("https://")
            or pdf_url in seen
        ):
            continue
        seen.add(pdf_url)
        raw_license = location.get("license") or location.get("license_id")
        licence_url = normalize_openalex_license(raw_license)
        if is_supported_open_license(licence_url):
            return location, str(pdf_url), str(licence_url)
    return None, None, None


def candidate_from_openalex(doi: str, work: dict[str, Any]) -> Candidate:
    normalized = normalize_doi(doi)
    work_doi = normalize_doi(work.get("doi"))
    if work_doi and work_doi != normalized:
        raise ValueError(f"OpenAlex DOI mismatch: expected {normalized}, received {work_doi}")

    location, pdf_url, licence_url = _openalex_location(work)
    title = str(work.get("title") or "Untitled scholarly work").strip()
    authors = [
        (entry.get("author") or {}).get("display_name")
        for entry in (work.get("authorships") or [])[:8]
        if isinstance(entry, dict)
    ]
    author = ", ".join(name for name in authors if name) or None
    year = work.get("publication_year")
    abstract = reconstruct_abstract(work.get("abstract_inverted_index"))

    location = location or {}
    source = location.get("source") or {}
    landing_page = (
        location.get("landing_page_url")
        or source.get("homepage_url")
        or (work.get("primary_location") or {}).get("landing_page_url")
    )
    chosen_url = pdf_url or f"https://doi.org/{normalized}"
    source_domain = domain_of(landing_page or pdf_url or chosen_url) or "doi.org"
    source_name = source.get("display_name") or (
        "Open-access repository" if pdf_url else "OpenAlex scholarly metadata"
    )

    metadata: dict[str, Any] = {
        "discovery_method": "openalex_api",
        "openalex_id": work.get("id"),
        "source_domain": source_domain,
        "source_landing_page": landing_page,
        "publisher": source_name,
        "is_oa": bool((work.get("open_access") or {}).get("is_oa")),
        "cited_by_count": work.get("cited_by_count"),
        "targeted_doi_recovery": True,
        "full_text_available": bool(pdf_url),
    }
    if pdf_url and licence_url:
        metadata.update({
            "pdf_url": pdf_url,
            "license": location.get("license") or location.get("license_id"),
            "license_url": licence_url,
            "license_evidence_source": "OpenAlex location metadata; publisher verification still required",
            "rights_evidence_candidate_url": landing_page or pdf_url,
            "rights_evidence_license_candidate_url": licence_url,
        })

    return Candidate(
        url=chosen_url,
        title=title,
        source_name=str(source_name),
        source_domain=source_domain,
        source_category="scholarly_research",
        authority_base=72.0,
        trust_tier="B1",
        author=author,
        published_at=str(year) if year else None,
        abstract=abstract or None,
        doi=normalized,
        licence_url=licence_url,
        open_access=bool((work.get("open_access") or {}).get("is_oa")),
        document_type="peer_reviewed_article" if work.get("type") == "article" else "research_report",
        metadata=metadata,
    )


def candidate_from_crossref(doi: str, message: dict[str, Any]) -> Candidate:
    normalized = normalize_doi(doi)
    work_doi = normalize_doi(message.get("DOI"))
    if work_doi and work_doi != normalized:
        raise ValueError(f"Crossref DOI mismatch: expected {normalized}, received {work_doi}")

    title_values = message.get("title") or []
    title = str(title_values[0] if title_values else "Untitled scholarly work")
    authors = []
    for entry in (message.get("author") or [])[:8]:
        name = " ".join(
            str(entry.get(key) or "").strip()
            for key in ("given", "family")
            if entry.get(key)
        )
        if name:
            authors.append(name)
    date_obj = message.get("published-print") or message.get("published-online") or message.get("published") or {}
    date_parts = date_obj.get("date-parts") or []
    year = str(date_parts[0][0]) if date_parts and date_parts[0] else None
    abstract = html.unescape(re.sub(r"<[^>]+>", " ", str(message.get("abstract") or "")))
    abstract = re.sub(r"\s+", " ", abstract).strip()

    selected_pdf = None
    selected_license = None
    for link in message.get("link") or []:
        if "application/pdf" not in str(link.get("content-type") or "").lower():
            continue
        for licence in message.get("license") or []:
            url = str(licence.get("URL") or "")
            if is_supported_open_license(url):
                selected_pdf = str(link.get("URL") or "")
                selected_license = url
                break
        if selected_pdf:
            break

    chosen_url = selected_pdf or f"https://doi.org/{normalized}"
    if selected_pdf and not chosen_url.lower().startswith("https://"):
        selected_pdf = None
        selected_license = None
        chosen_url = f"https://doi.org/{normalized}"
    source_domain = domain_of(chosen_url) or "doi.org"
    metadata: dict[str, Any] = {
        "discovery_method": "crossref_api",
        "source_domain": source_domain,
        "targeted_doi_recovery": True,
        "full_text_available": bool(selected_pdf),
    }
    if selected_pdf:
        metadata.update({
            "pdf_link": selected_pdf,
            "license_url": selected_license,
            "license_evidence_source": "Crossref metadata; publisher verification still required",
            "rights_evidence_candidate_url": str(message.get("URL") or chosen_url),
            "rights_evidence_license_candidate_url": selected_license,
        })

    return Candidate(
        url=chosen_url,
        title=title,
        source_name="Crossref-indexed publisher",
        source_domain=source_domain,
        source_category="scholarly_research",
        authority_base=68.0,
        trust_tier="B2",
        author=", ".join(authors) or None,
        published_at=year,
        abstract=abstract or None,
        doi=normalized,
        licence_url=selected_license,
        open_access=bool(selected_license),
        document_type="peer_reviewed_article",
        metadata=metadata,
    )


def load_benchmark_dois(dataset: Path) -> list[str]:
    found: set[str] = set()
    with dataset.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid benchmark JSONL line {line_number}: {exc}") from exc
            for value in item.get("expected_dois") or []:
                doi = normalize_doi(value)
                if not doi:
                    raise ValueError(f"Invalid benchmark DOI on line {line_number}: {value!r}")
                found.add(doi)
    return sorted(found)


async def _fetch_one(
    client: httpx.AsyncClient,
    doi: str,
    semaphore: asyncio.Semaphore,
    mailto: str = "",
    api_key: str = "",
    crossref_mailto: str = "",
) -> tuple[str, Candidate | None, str]:
    async with semaphore:
        params = {"filter": f"doi:https://doi.org/{doi}", "per-page": "1"}
        if mailto:
            params["mailto"] = mailto
        if api_key:
            params["api_key"] = api_key
        openalex_candidate = None
        metadata_source = "openalex"
        try:
            response = await client.get("https://api.openalex.org/works", params=params)
            if response.status_code == 200:
                results = response.json().get("results") or []
                for work in results:
                    if normalize_doi(work.get("doi")) == doi:
                        candidate = candidate_from_openalex(doi, work)
                        if candidate.metadata.get("full_text_available"):
                            return doi, candidate, "openalex"
                        # Keep metadata as a fallback, but still ask Crossref for
                        # a publisher/repository PDF with a separately recorded licence.
                        openalex_candidate = candidate
                        break
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            log.warning("OpenAlex lookup failed for %s: %s", doi, exc)

        try:
            crossref_params = {"mailto": crossref_mailto} if crossref_mailto else None
            response = await client.get(
                f"https://api.crossref.org/works/{doi}",
                params=crossref_params,
            )
            if response.status_code == 200:
                message = response.json().get("message") or {}
                if normalize_doi(message.get("DOI")) == doi:
                    crossref_candidate = candidate_from_crossref(doi, message)
                    if crossref_candidate.metadata.get("full_text_available"):
                        return doi, crossref_candidate, "crossref"
                    if openalex_candidate is None:
                        openalex_candidate = crossref_candidate
                        metadata_source = "crossref"
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            log.warning("Crossref lookup failed for %s: %s", doi, exc)

    if openalex_candidate is not None:
        return doi, openalex_candidate, f"{metadata_source}_metadata_only"
    return doi, None, "not_found"


async def discover_candidates(dois: list[str]) -> tuple[list[Candidate], dict[str, str]]:
    settings = get_settings()
    headers = {"User-Agent": settings.user_agent}
    timeout = httpx.Timeout(settings.request_timeout_seconds)
    async with httpx.AsyncClient(
        headers=headers,
        timeout=timeout,
        follow_redirects=True,
    ) as client:
        semaphore = asyncio.Semaphore(3)
        results = await asyncio.gather(*(
            _fetch_one(
                client,
                doi,
                semaphore,
                settings.openalex_mailto,
                settings.openalex_api_key,
                settings.crossref_mailto,
            )
            for doi in dois
        ))

    candidates: list[Candidate] = []
    states: dict[str, str] = {}
    for doi, candidate, source in results:
        if candidate is None:
            states[doi] = "not_found"
        else:
            candidates.append(candidate)
            states[doi] = (
                "licensed_pdf_candidate"
                if candidate.metadata.get("full_text_available")
                else "metadata_only_candidate"
            )
            states[doi] += f" ({source})"
    return candidates, states


async def run_acquisition(candidates: list[Candidate], source_config: Path) -> dict[str, Any]:
    from .crawler import AcquisitionCrawler
    from .db import init_db

    if not candidates:
        return {"considered": 0, "acquired": 0, "metadata_only": 0, "skipped": 0}
    init_db()
    return await AcquisitionCrawler(source_config).run(candidates, limit=len(candidates))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Resolve benchmark DOIs and prepare licence-gated recovery candidates"
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--candidates-out", type=Path, default=DEFAULT_CANDIDATES)
    parser.add_argument("--report-out", type=Path, default=DEFAULT_REPORT)
    parser.add_argument(
        "--acquire",
        action="store_true",
        help="run candidates through the standard robots-aware crawler",
    )
    parser.add_argument(
        "--sources",
        type=Path,
        default=PROJECT_ROOT / "sources" / "sources.yaml",
    )
    args = parser.parse_args()

    dois = load_benchmark_dois(args.dataset)
    candidates, states = asyncio.run(discover_candidates(dois))
    args.candidates_out.parent.mkdir(parents=True, exist_ok=True)
    with args.candidates_out.open("w", encoding="utf-8") as handle:
        for candidate in candidates:
            handle.write(json.dumps(asdict(candidate), ensure_ascii=False) + "\n")

    acquisition = None
    if args.acquire:
        acquisition = asyncio.run(run_acquisition(candidates, args.sources))

    report = {
        "dataset": str(args.dataset),
        "unique_expected_dois": len(dois),
        "candidates_created": len(candidates),
        "licensed_pdf_candidates": sum(
            1 for candidate in candidates if candidate.metadata.get("full_text_available")
        ),
        "metadata_only_candidates": sum(
            1 for candidate in candidates if not candidate.metadata.get("full_text_available")
        ),
        "not_found": sum(1 for state in states.values() if state == "not_found"),
        "doi_states": states,
        "candidates_file": str(args.candidates_out),
        "acquisition_requested": bool(args.acquire),
        "acquisition": acquisition,
        "rights_note": (
            "Only explicit CC BY, CC BY-SA or CC0 location licences are eligible for PDF "
            "acquisition. API-returned evidence URLs are candidates, not reviewed evidence. "
            "Acquired documents remain pending rights review. Verify the publisher or "
            "repository licence before recording a cleared rights state."
        ),
    }
    args.report_out.parent.mkdir(parents=True, exist_ok=True)
    args.report_out.write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    print(f"\nSaved DOI recovery report to {args.report_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
