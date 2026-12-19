from __future__ import annotations
import asyncio
import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse, urlsplit

try:
    import feedparser
except ImportError:  # A minimal XML fallback keeps RSS discovery available without the optional parser.
    feedparser = None
import httpx
import yaml
from urllib.robotparser import RobotFileParser

from .config import get_settings
from .utils import canonicalize_url, domain_of, is_domain_allowed

log = logging.getLogger(__name__)

# OpenAlex uses normalized licence vocabulary values such as "cc-by".
OPENALEX_REUSE_LICENSES = {
    "cc-by": "https://creativecommons.org/licenses/by/4.0/",
    "cc-by-sa": "https://creativecommons.org/licenses/by-sa/4.0/",
    "public-domain": "https://creativecommons.org/publicdomain/zero/1.0/",
    "cc0": "https://creativecommons.org/publicdomain/zero/1.0/",
}


def normalize_openalex_license(value: str | None) -> str | None:
    """Map known reusable OpenAlex identifiers to canonical licence URLs.

    Unknown or restrictive identifiers remain unapproved. Normalization is
    not legal approval; crawler rights checks and human review remain required.
    """
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() == "https" and (parsed.hostname or "").lower() == "creativecommons.org":
        return raw
    if parsed.scheme or parsed.netloc:
        if (parsed.hostname or "").lower() != "openalex.org":
            return None
        parts = parsed.path.rstrip("/").split("/")
        if len(parts) != 3 or parts[-2] != "licenses":
            return None
        slug = parts[-1].lower()
    else:
        slug = raw.lower()
    return OPENALEX_REUSE_LICENSES.get(slug)


@dataclass
class Candidate:
    url: str
    title: str = ""
    source_name: str = "Unknown source"
    source_domain: str = ""
    source_category: str = "general"
    authority_base: float = 55
    trust_tier: str = "C2"
    author: str | None = None
    published_at: str | None = None
    abstract: str | None = None
    doi: str | None = None
    licence_url: str | None = None
    open_access: bool = False
    document_type: str = "article"
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def canonical_url(self) -> str:
        return canonicalize_url(self.url)


class SourceRegistry:
    def __init__(self, path: Path):
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        self.raw = raw
        self.sources = raw.get("sources", [])
        self.queries = raw.get("scholarly_queries", [])
        self.by_domain = {s["domain"].lower(): s for s in self.sources}

    def source_for_domain(self, domain: str) -> dict[str, Any] | None:
        domain = domain.lower().removeprefix("www.")
        for key, source in self.by_domain.items():
            if domain == key or domain.endswith("." + key):
                return source
        return None


class RobotsCache:
    def __init__(self, client: httpx.AsyncClient, user_agent: str):
        self.client = client
        self.user_agent = user_agent
        self._cache: dict[str, RobotFileParser] = {}

    async def allowed(self, url: str) -> bool:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self._cache:
            robots_url = origin + "/robots.txt"
            parser = RobotFileParser()
            parser.set_url(robots_url)
            try:
                response = await self.client.get(robots_url)
                if response.status_code == 200:
                    parser.parse(response.text.splitlines())
                elif response.status_code in (401, 403):
                    parser.parse(["User-agent: *", "Disallow: /"])
                else:
                    parser.parse([])
            except httpx.HTTPError:
                # Fail closed when robots cannot be checked.
                parser.parse(["User-agent: *", "Disallow: /"])
            self._cache[origin] = parser
        return self._cache[origin].can_fetch(self.user_agent, url)


class DiscoveryEngine:
    def __init__(self, config_path: Path):
        self.registry = SourceRegistry(config_path)
        self.settings = get_settings()

    async def discover(
        self,
        per_source_limit: int = 100,
        use_scholarly_apis: bool = True,
        on_batch: Callable[[list[Candidate]], None] | None = None,
    ) -> list[Candidate]:
        """Discover candidates and checkpoint each completed source/API page."""
        headers = {"User-Agent": self.settings.user_agent}
        timeout = httpx.Timeout(self.settings.request_timeout_seconds)
        async with httpx.AsyncClient(
            headers=headers, timeout=timeout, follow_redirects=True,
            transport=httpx.AsyncHTTPTransport(retries=3)
        ) as client:
            robots = RobotsCache(client, self.settings.user_agent)
            found: dict[str, Candidate] = {}

            def accept_batch(batch: list[Candidate]) -> None:
                new_items: list[Candidate] = []
                for candidate in batch:
                    key = candidate.canonical_url
                    if key not in found:
                        found[key] = candidate
                        new_items.append(candidate)
                if new_items and on_batch:
                    on_batch(new_items)

            def accept_relevant_batch(batch: list[Candidate]) -> None:
                accept_batch([
                    candidate for candidate in batch
                    if self._candidate_is_relevant(candidate)
                ])

            for source in self.registry.sources:
                if source.get("access_mode") == "api":
                    continue
                candidates = await self._discover_configured_source(
                    client, robots, source, per_source_limit
                )
                accept_batch(candidates)

            if use_scholarly_apis:
                academic = await self._discover_openalex(
                    client, per_source_limit, on_batch=accept_relevant_batch
                )
                accept_relevant_batch(academic)

                arxiv = await self._discover_arxiv(
                    client, per_source_limit, on_batch=accept_relevant_batch
                )
                accept_relevant_batch(arxiv)

                crossref = await self._discover_crossref(
                    client, per_source_limit, on_batch=accept_relevant_batch
                )
                accept_relevant_batch(crossref)

            return list(found.values())

    async def _discover_configured_source(self, client: httpx.AsyncClient, robots: RobotsCache,
                                          source: dict[str, Any], limit: int) -> list[Candidate]:
        base_domain = source["domain"]
        if source.get("access_mode") == "seed_only" and not source.get("seeds"):
            return []
        urls: list[str] = list(source.get("seeds", []))
        sitemap_urls = list(source.get("sitemap_urls", []))
        rss_urls = list(source.get("rss_urls", []))
        if source.get("access_mode") == "sitemap":
            try:
                robots_url = source["base_url"].rstrip("/") + "/robots.txt"
                response = await client.get(robots_url)
                if response.status_code == 200:
                    for line in response.text.splitlines():
                        if line.lower().startswith("sitemap:"):
                            sitemap_urls.append(line.split(":", 1)[1].strip())
            except httpx.HTTPError:
                log.warning("Could not inspect robots sitemap for %s", source["name"])

        sitemap_seen: set[str] = set()
        async def expand_sitemap(sitemap_url: str, depth: int = 0) -> None:
            if len(urls) >= limit or depth > 2 or sitemap_url in sitemap_seen:
                return
            sitemap_seen.add(sitemap_url)
            try:
                if self.settings.respect_robots_txt and not await robots.allowed(sitemap_url):
                    log.info("Robots disallow sitemap %s", sitemap_url)
                    return
                response = await client.get(sitemap_url)
                if response.status_code != 200:
                    return
                locations, nested = self._parse_sitemap_entries(response.text, sitemap_url, limit)
                for nested_url in nested:
                    if len(urls) >= limit:
                        break
                    await expand_sitemap(nested_url, depth + 1)
                urls.extend(locations)
            except (httpx.HTTPError, ET.ParseError) as exc:
                log.warning("Sitemap failure %s: %s", sitemap_url, exc)

        for sitemap_url in list(dict.fromkeys(sitemap_urls)):
            if len(urls) >= limit:
                break
            await expand_sitemap(sitemap_url)

        for rss_url in rss_urls:
            if len(urls) >= limit:
                break
            try:
                if self.settings.respect_robots_txt and not await robots.allowed(rss_url):
                    continue
                response = await client.get(rss_url)
                if response.status_code == 200:
                    if feedparser is not None:
                        feed = feedparser.parse(response.text)
                        feed_links = [entry.get("link") for entry in feed.entries]
                    else:
                        root = ET.fromstring(response.text)
                        feed_links = []
                        for element in root.iter():
                            if element.tag.endswith("link"):
                                link = element.attrib.get("href") or element.text
                                if link:
                                    feed_links.append(link.strip())
                    for link in feed_links[:limit - len(urls)]:
                        if link:
                            urls.append(link)
            except (httpx.HTTPError, Exception) as exc:
                log.warning("RSS discovery failure %s: %s", rss_url, exc)

        candidates: list[Candidate] = []
        seed_urls = set(source.get("seeds", []))
        for url in list(dict.fromkeys(urls))[:limit]:
            if not is_domain_allowed(url, base_domain):
                continue
            if url not in seed_urls and not self._url_looks_relevant(url):
                continue
            if self.settings.respect_robots_txt and not await robots.allowed(url):
                continue
            candidates.append(Candidate(
                url=url, source_name=source["name"], source_domain=base_domain,
                source_category=source.get("category", "general"),
                authority_base=float(source.get("authority_base", 55)),
                trust_tier=source.get("trust_tier", "C2"),
                metadata={"discovery_method": "seed_or_sitemap", "source_notes": source.get("notes", "")},
            ))
        return candidates

    @staticmethod
    def _parse_sitemap_entries(xml_text: str, sitemap_url: str, limit: int) -> tuple[list[str], list[str]]:
        root = ET.fromstring(xml_text)
        urls: list[str] = []
        nested: list[str] = []
        for element in root.iter():
            if element.tag.endswith("loc") and element.text:
                loc = element.text.strip()
                if loc.lower().endswith(".xml") or "sitemapindex" in root.tag.lower():
                    nested.append(loc)
                else:
                    urls.append(loc)
            if len(urls) + len(nested) >= limit:
                break
        return urls, nested

    @staticmethod
    def _candidate_is_relevant(candidate: Candidate) -> bool:
        """Conservative XAU/USD topic gate for scholarly API results."""
        value = " ".join((candidate.title or "", candidate.abstract or "", candidate.url or "")).lower()
        value = re.sub(r"[^a-z0-9]+", " ", value).strip()
        excluded = (
            "unemployment insurance", "wage records", "wage record",
            "quarterly census of employment", "benefit claims microdata",
            "workers compensation claims",
        )
        if any(term in value for term in excluded):
            return False
        relevant_terms = (
            "gold", "xauusd", "xau", "bullion", "precious metals",
            "gold price", "gold market", "gold futures", "real yield",
            "real interest rate", "us dollar", "dollar index", "dxy",
            "treasury yield", "federal reserve", "fomc", "monetary policy",
            "inflation", "consumer price index", "cpi", "pce",
            "central bank", "safe haven", "risk aversion", "commodity price",
            "commodity futures", "foreign exchange", "exchange rate",
            "currency market", "forex", "cftc", "commitments of traders",
            "market microstructure", "market liquidity", "financial volatility",
            "volatility forecasting", "economic uncertainty", "geopolitical risk",
            "nonfarm payroll", "labor market", "labour market",
        )
        return any(term in value for term in relevant_terms)

    @staticmethod
    def _url_looks_relevant(url: str) -> bool:
        value = re.sub(r"[^a-z0-9]+", " ", url.lower())
        terms = (
            "gold", "bullion", "precious", "commodity", "inflation", "interest rate",
            "real yield", "treasury", "federal reserve", "fomc", "monetary policy",
            "dollar", "currency", "forex", "foreign exchange", "financial stability",
            "economic outlook", "cpi", "pce", "central bank", "futures",
            "positioning", "cftc", "reserve", "nonfarm payroll", "labor market",
            "labour market", "safe haven", "market liquidity",
        )
        return any(term in value for term in terms)

    async def _discover_openalex(
        self,
        client: httpx.AsyncClient,
        limit: int,
        on_batch: Callable[[list[Candidate]], None] | None = None,
    ) -> list[Candidate]:
        source = self.registry.source_for_domain("openalex.org") or {}
        headers = {}
        results: list[Candidate] = []
        per_page = min(25, max(5, limit))
        # Allow deep, resumable discovery runs; 40 pages x 25 works per query is the hard safety cap.
        pages_per_query = max(1, min(40, (limit + per_page - 1) // per_page))
        state_path = self.settings.reports_dir / "openalex_discovery_state.json"
        try:
            state_payload = json.loads(state_path.read_text(encoding="utf-8"))
            query_state = state_payload.get("queries", {})
            if not isinstance(query_state, dict):
                query_state = {}
        except FileNotFoundError:
            query_state = {}
        except (OSError, ValueError, TypeError) as exc:
            log.warning("Could not read OpenAlex discovery checkpoint; starting from first page: %s", exc)
            query_state = {}

        def save_query_state(query: str, cursor_value: str | None, complete: bool) -> None:
            query_state[query] = {
                "cursor": cursor_value or "",
                "complete": complete,
                "updated_at": datetime.now().astimezone().isoformat(),
            }
            state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = state_path.with_name(state_path.name + ".tmp")
            temporary.write_text(
                json.dumps({"queries": query_state}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temporary.replace(state_path)

        for query in self.registry.queries:
            existing_state = query_state.get(query) or {}
            if existing_state.get("complete"):
                continue
            cursor = existing_state.get("cursor") or "*"
            for _page in range(pages_per_query):
                page_results_start = len(results)
                params: dict[str, Any] = {
                    "search": query,
                    "filter": (
                        "has_content.pdf:true,"
                        "locations.license:cc-by|cc-by-sa|public-domain,"
                        "type:article|preprint|book-chapter|report"
                    ),
                    "per-page": per_page,
                    "cursor": cursor,
                    "select": "id,doi,title,publication_year,authorships,primary_location,best_oa_location,locations,content_urls,cited_by_count,type,open_access,abstract_inverted_index",
                }
                if self.settings.openalex_api_key:
                    params["api_key"] = self.settings.openalex_api_key
                if self.settings.openalex_mailto:
                    params["mailto"] = self.settings.openalex_mailto
                try:
                    response = await client.get("https://api.openalex.org/works", params=params, headers=headers)
                    response.raise_for_status()
                    payload = response.json()
                    for work in payload.get("results", []):
                        # The best OA location may not be the location with a
                        # reusable licence. Inspect all returned copies.
                        location_candidates = [
                            work.get("best_oa_location") or {},
                            work.get("primary_location") or {},
                            *(work.get("locations") or []),
                        ]
                        content_pdf_url = (work.get("content_urls") or {}).get("pdf")
                        use_content_api = bool(
                            content_pdf_url
                            and self.settings.openalex_api_key
                            and self.settings.openalex_content_api_enabled
                        )
                        selected_location = None
                        selected_license_url = None
                        seen_pdf_urls: set[str] = set()
                        for location_candidate in location_candidates:
                            if not isinstance(location_candidate, dict):
                                continue
                            pdf_candidate = location_candidate.get("pdf_url")
                            if pdf_candidate and pdf_candidate in seen_pdf_urls:
                                continue
                            if pdf_candidate:
                                seen_pdf_urls.add(pdf_candidate)
                            raw_license = (
                                location_candidate.get("license")
                                or location_candidate.get("license_id")
                            )
                            license_url = normalize_openalex_license(raw_license)
                            if license_url and pdf_candidate:
                                selected_location = location_candidate
                                selected_license_url = license_url
                                break
                        if not selected_location:
                            continue

                        source_pdf_url = selected_location.get("pdf_url")
                        # Prefer OpenAlex's own cached PDF endpoint when an API key is
                        # configured; otherwise use the licensed repository copy.
                        pdf_url = content_pdf_url if use_content_api else source_pdf_url
                        if not pdf_url:
                            continue
                        url = pdf_url
                        abstract = self._reconstruct_abstract(work.get("abstract_inverted_index"))
                        authors = [a.get("author", {}).get("display_name") for a in work.get("authorships", [])[:5]]
                        raw_license = (
                            selected_location.get("license")
                            or selected_location.get("license_id")
                        )
                        source_name = (
                            (selected_location.get("source") or {}).get("display_name")
                            or "OpenAlex-discovered scholarly work"
                        )
                        source_url = (
                            selected_location.get("landing_page_url")
                            or source_pdf_url
                            or content_pdf_url
                        )
                        results.append(Candidate(
                            url=url, title=work.get("title") or "Untitled scholarly work",
                            source_name=source_name,
                            source_domain=domain_of(source_url),
                            source_category="scholarly_research", authority_base=62.0,
                            trust_tier="B2", author=", ".join(filter(None, authors)) or None,
                            published_at=str(work.get("publication_year")) if work.get("publication_year") else None,
                            abstract=abstract, doi=work.get("doi"),
                            licence_url=selected_license_url,
                            open_access=bool(work.get("open_access", {}).get("is_oa")),
                            document_type="research_report" if work.get("type") == "report" else "peer_reviewed_article",
                            metadata={
                                "discovery_method": "openalex_api",
                                "openalex_id": work.get("id"),
                                "cited_by_count": work.get("cited_by_count"),
                                "is_oa": bool(work.get("open_access", {}).get("is_oa")),
                                "pdf_url": pdf_url,
                                "content_api_url": content_pdf_url,
                                "content_api_download": use_content_api,
                                "source_pdf_url": source_pdf_url,
                                "source_landing_page": selected_location.get("landing_page_url"),
                                "source_domain": domain_of(source_url),
                                "license": raw_license,
                                "license_url": selected_license_url,
                                "location_version": selected_location.get("version"),
                                "discovered_by": "OpenAlex",
                                "publisher": source_name,
                            },
                        ))
                    if on_batch and len(results) > page_results_start:
                        on_batch(results[page_results_start:])
                    next_cursor = payload.get("meta", {}).get("next_cursor")
                    complete = not next_cursor or not payload.get("results")
                    save_query_state(query, next_cursor, complete)
                    cursor = next_cursor
                    if complete:
                        break
                    await asyncio.sleep(max(0.5, self.settings.per_domain_delay_seconds))
                except (httpx.HTTPError, ValueError) as exc:
                    safe_error = re.sub(r"(?i)(api_key=)[^&\s]+", r"\1[REDACTED]", str(exc))
                    log.warning("OpenAlex query failed (%s): %s", query, safe_error)
                    break
        return results

    async def _discover_crossref(
        self,
        client: httpx.AsyncClient,
        limit: int,
        on_batch: Callable[[list[Candidate]], None] | None = None,
    ) -> list[Candidate]:
        results: list[Candidate] = []
        headers = {"User-Agent": self.settings.user_agent}
        if self.settings.crossref_mailto:
            headers["mailto"] = self.settings.crossref_mailto
        for query in self.registry.queries[: min(5, len(self.registry.queries))]:
            query_start = len(results)
            try:
                response = await client.get("https://api.crossref.org/works", params={"query": query, "rows": min(100, max(10, limit))}, headers=headers)
                response.raise_for_status()
                items = response.json().get("message", {}).get("items", [])
                for item in items:
                    title = (item.get("title") or [None])[0]
                    doi = item.get("DOI")
                    url = item.get("URL") or (f"https://doi.org/{doi}" if doi else None)
                    if not url:
                        continue
                    author_list = item.get("author", [])
                    authors = [" ".join(filter(None, [a.get("given"), a.get("family")])) for a in author_list[:5]]
                    date_parts = (item.get("published", {}).get("date-parts") or [[None]])[0]
                    published = str(date_parts[0]) if date_parts and date_parts[0] else None
                    links = item.get("link", [])
                    pdf_link = next((link.get("URL") for link in links if "pdf" in (link.get("content-type", "").lower())), None)
                    licenses = item.get("license", [])
                    license_url = licenses[0].get("URL") if licenses else None
                    results.append(Candidate(
                        url=pdf_link or url, title=title or "Untitled Crossref work",
                        source_name=item.get("publisher") or "Crossref-discovered scholarly work", source_domain=domain_of(pdf_link or url),
                        source_category="scholarly_metadata", authority_base=60, trust_tier="B2",
                        author=", ".join(authors) or None, published_at=published, doi=doi,
                        licence_url=license_url, open_access=bool(license_url),
                        document_type="peer_reviewed_article",
                        metadata={"discovery_method": "crossref_api", "crossref_doi": doi,
                                  "pdf_link": pdf_link, "license": license_url,
                                  "publisher": (item.get("publisher") or ""), "discovered_by": "Crossref"},
                    ))
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("Crossref query failed (%s): %s", query, exc)
            if on_batch and len(results) > query_start:
                on_batch(results[query_start:])
            await asyncio.sleep(max(0.5, self.settings.per_domain_delay_seconds))
        return results

    async def _discover_arxiv(
        self,
        client: httpx.AsyncClient,
        limit: int,
        on_batch: Callable[[list[Candidate]], None] | None = None,
    ) -> list[Candidate]:
        # arXiv preprints are clearly labelled as preprints, not peer-reviewed papers.
        results: list[Candidate] = []
        queries = ["all:gold AND (all:finance OR all:economics)", "all:commodity AND all:volatility", "all:financial AND all:market AND all:regime"]
        for query in queries:
            query_start = len(results)
            try:
                response = await client.get("https://export.arxiv.org/api/query", params={
                    "search_query": query, "start": 0, "max_results": min(100, max(20, limit)), "sortBy": "relevance"
                })
                response.raise_for_status()
                root = ET.fromstring(response.text)
                ns = {"a": "http://www.w3.org/2005/Atom"}
                for entry in root.findall("a:entry", ns):
                    entry_id = (entry.findtext("a:id", default="", namespaces=ns)).strip()
                    title = " ".join((entry.findtext("a:title", default="", namespaces=ns)).split())
                    summary = " ".join((entry.findtext("a:summary", default="", namespaces=ns)).split())
                    published = entry.findtext("a:published", default="", namespaces=ns)[:10]
                    authors = [a.findtext("a:name", default="", namespaces=ns) for a in entry.findall("a:author", ns)[:5]]
                    if not entry_id:
                        continue
                    arxiv_id = entry_id.rsplit("/", 1)[-1]
                    results.append(Candidate(
                        url=f"https://arxiv.org/pdf/{arxiv_id}", title=title,
                        source_name="arXiv", source_domain="arxiv.org", source_category="preprint",
                        authority_base=60, trust_tier="B2", author=", ".join(filter(None, authors)) or None,
                        published_at=published, abstract=summary, open_access=True,
                        document_type="preprint", metadata={"discovery_method": "arxiv_api", "abstract_url": entry_id,
                                                                  "peer_reviewed": False},
                    ))
            except (httpx.HTTPError, ET.ParseError) as exc:
                log.warning("arXiv query failed (%s): %s", query, exc)
            if on_batch and len(results) > query_start:
                on_batch(results[query_start:])
            await asyncio.sleep(max(0.5, self.settings.per_domain_delay_seconds))
        return results

    @staticmethod
    def _reconstruct_abstract(index: dict[str, list[int]] | None) -> str | None:
        if not index:
            return None
        words = []
        for word, positions in index.items():
            for position in positions:
                words.append((position, word))
        return " ".join(word for _, word in sorted(words))
