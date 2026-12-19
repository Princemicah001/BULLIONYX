from types import SimpleNamespace

import httpx
import pytest

from gie.discovery import Candidate
from gie.crawler import (
    AcquisitionCrawler,
    DownloadTooLarge,
    _license_is_permissive,
    _may_download_scholarly_full_text,
    _metadata_record_can_be_reacquired,
)


class _ChunkedStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        return None


def _crawler(max_download_mb: int = 1) -> AcquisitionCrawler:
    crawler = object.__new__(AcquisitionCrawler)
    crawler.settings = SimpleNamespace(max_download_mb=max_download_mb)
    return crawler


@pytest.mark.asyncio
async def test_streamed_download_returns_body_when_within_limit():
    payload = b"research paper"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=payload))
    async with httpx.AsyncClient(transport=transport) as client:
        response, body = await _crawler()._get_with_retries(client, "https://example.org/paper.pdf")

    assert response.status_code == 200
    assert body == payload


@pytest.mark.asyncio
async def test_download_rejects_oversized_content_length_before_reading_body():
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"content-length": str(1024 * 1024 + 1)},
            content=b"x",
        )
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(DownloadTooLarge, match="Content-Length"):
            await _crawler()._get_with_retries(client, "https://example.org/oversized.pdf")


@pytest.mark.asyncio
async def test_download_rejects_oversized_stream_without_content_length():
    payload = b"x" * (1024 * 1024 + 1)
    chunks = [payload[:400_000], payload[400_000:800_000], payload[800_000:]]
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, stream=_ChunkedStream(chunks))
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(DownloadTooLarge, match="Stream exceeded"):
            await _crawler()._get_with_retries(client, "https://example.org/no-length.pdf")


@pytest.mark.parametrize("url", [
    "https://creativecommons.org/licenses/by/4.0/",
    "https://creativecommons.org/licenses/by-sa/4.0/",
    "https://creativecommons.org/publicdomain/zero/1.0/",
])
def test_canonical_permissive_creative_commons_urls_are_recognised(url):
    assert _license_is_permissive(url)


@pytest.mark.parametrize("url", [
    "https://notcreativecommons.org/licenses/by/4.0/",
    "https://example.org/download?next=https://creativecommons.org/licenses/by/4.0/",
    "https://creativecommons.org/licenses/by-nc-nd/4.0/",
    "https://creativecommons.org/licenses/by-nc/4.0/",
    "http://creativecommons.org/licenses/by/4.0/",
    "https://creativecommons.org/terms/",
    None,
])
def test_noncanonical_or_restrictive_licence_urls_are_not_accepted(url):
    assert not _license_is_permissive(url)


@pytest.mark.parametrize("method", ["openalex_api", "crossref_api", "arxiv_api"])
def test_scholarly_api_download_requires_a_verified_reuse_licence_by_default(method):
    assert not _may_download_scholarly_full_text(method, None)
    assert not _may_download_scholarly_full_text(method, "https://creativecommons.org/licenses/by-nc/4.0/")


@pytest.mark.parametrize("method", ["openalex_api", "crossref_api", "arxiv_api"])
def test_scholarly_api_download_accepts_canonical_permissive_licence(method):
    assert _may_download_scholarly_full_text(method, "https://creativecommons.org/licenses/by/4.0/")


@pytest.mark.parametrize("method", ["openalex_api", "crossref_api", "arxiv_api"])
def test_explicit_override_allows_download_but_does_not_change_rights_review(method):
    assert _may_download_scholarly_full_text(method, None, allow_unverified=True)


def test_non_api_sources_keep_their_source_registry_access_policy():
    assert _may_download_scholarly_full_text("seed_or_sitemap", None)


def test_duplicate_reference_retains_provenance_without_reusing_file_hash(monkeypatch):
    captured = []
    monkeypatch.setattr("gie.crawler.insert_or_update_document", lambda row: captured.append(row))
    crawler = object.__new__(AcquisitionCrawler)
    crawler.duplicates = 0
    candidate = Candidate(
        url="https://second.example/paper.pdf",
        title="Same paper from another repository",
        source_name="Second Repository",
        source_domain="second.example",
        source_category="repository",
        abstract="A short research abstract.",
        doi="10.1000/duplicate",
    )

    crawler._store_duplicate_reference(
        candidate,
        12,
        "https://second.example/paper.pdf",
        {"id": "original-doc", "canonical_url": "https://first.example/paper.pdf"},
        "a" * 64,
    )

    assert crawler.duplicates == 1
    assert len(captured) == 1
    assert captured[0]["status"] == "duplicate"
    assert captured[0]["sha256"] is None
    assert captured[0]["metadata"]["duplicate_of"] == "https://first.example/paper.pdf"
    assert captured[0]["metadata"]["rights_review"] == "pending_human_review"


def test_acquisition_failure_is_saved_as_retryable_document(monkeypatch):
    captured = []
    monkeypatch.setattr("gie.crawler.get_document_by_url", lambda url: None)
    monkeypatch.setattr("gie.crawler.insert_or_update_document", lambda row: captured.append(row))
    crawler = object.__new__(AcquisitionCrawler)
    crawler._source_id = lambda candidate: 7
    candidate = Candidate(
        url="https://research.example/gold-paper",
        title="Gold and interest rates",
        source_name="Research Institute",
        source_domain="research.example",
        source_category="research_report",
    )

    crawler._record_candidate_failure(candidate, RuntimeError("temporary network failure"))

    assert len(captured) == 1
    assert captured[0]["status"] == "failed"
    assert captured[0]["source_id"] == 7
    assert captured[0]["metadata"]["rights_review"] == "pending_human_review"
    assert "temporary network failure" in captured[0]["metadata"]["last_acquisition_error"]


def test_metadata_only_openalex_record_becomes_reacquirable_when_licence_is_verified():
    candidate = Candidate(
        url="https://repository.example/gold-paper.pdf",
        licence_url="https://creativecommons.org/licenses/by/4.0/",
        metadata={
            "discovery_method": "openalex_api",
            "pdf_url": "https://repository.example/gold-paper.pdf",
        },
    )
    assert _metadata_record_can_be_reacquired(candidate)


def test_metadata_only_openalex_record_is_not_reacquired_without_reuse_licence():
    candidate = Candidate(
        url="https://repository.example/gold-paper.pdf",
        metadata={
            "discovery_method": "openalex_api",
            "pdf_url": "https://repository.example/gold-paper.pdf",
        },
    )
    assert not _metadata_record_can_be_reacquired(candidate)
    assert _metadata_record_can_be_reacquired(candidate, allow_unverified=True)


def test_metadata_only_scholarly_record_without_full_text_link_is_not_reacquired():
    candidate = Candidate(
        url="https://doi.org/10.1000/example",
        licence_url="https://creativecommons.org/licenses/by/4.0/",
        metadata={"discovery_method": "crossref_api"},
    )
    assert not _metadata_record_can_be_reacquired(candidate)


@pytest.mark.asyncio
async def test_download_to_file_resumes_with_http_range(tmp_path):
    payload = b"complete-pdf-payload"
    calls = []

    def handler(request):
        calls.append(request.headers.get("range"))
        if request.headers.get("range") == "bytes=7-":
            return httpx.Response(
                206,
                headers={"content-range": f"bytes 7-{len(payload)-1}/{len(payload)}"},
                content=payload[7:],
                request=request,
            )
        return httpx.Response(200, content=payload, request=request)

    transport = httpx.MockTransport(handler)
    partial = tmp_path / "paper.part"
    partial.write_bytes(payload[:7])
    async with httpx.AsyncClient(transport=transport) as client:
        response, size = await _crawler()._download_to_file(
            client, "https://example.org/paper.pdf", partial
        )

    assert response.status_code == 206
    assert calls == ["bytes=7-"]
    assert size == len(payload)
    assert partial.read_bytes() == payload


@pytest.mark.asyncio
async def test_download_to_file_restarts_when_server_ignores_range(tmp_path):
    payload = b"full-file-from-server"
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=payload, request=request)
    )
    partial = tmp_path / "paper.part"
    partial.write_bytes(b"stale-partial-data")
    async with httpx.AsyncClient(transport=transport) as client:
        _, size = await _crawler()._download_to_file(
            client, "https://example.org/paper.pdf", partial
        )
    assert size == len(payload)
    assert partial.read_bytes() == payload


def test_linked_pdf_discovery_only_queues_same_source_pdf_links():
    parent = Candidate(
        url="https://research.example/article",
        title="Gold and real yields",
        source_name="Research Institute",
        source_domain="research.example",
        source_category="research_report",
    )
    html = '''
      <a href="/files/gold-study.pdf">Download PDF</a>
      <a href="https://cdn.other.example/paper.pdf">External PDF</a>
      <a href="/about">About</a>
    '''
    links = AcquisitionCrawler._linked_pdf_candidates(
        html, "https://research.example/article", parent
    )
    assert len(links) == 1
    assert links[0].url == "https://research.example/files/gold-study.pdf"
    assert links[0].metadata["discovery_method"] == "linked_pdf"



def test_sensitive_query_parameters_are_removed_from_persisted_download_urls():
    from gie.crawler import _safe_metadata_url

    raw = "https://content.openalex.org/works/W123.pdf?api_key=secret&token=other#part"
    assert _safe_metadata_url(raw) == "https://content.openalex.org/works/W123.pdf"


def test_openalex_signed_redirect_is_trusted_only_when_handed_off_by_openalex():
    from gie.crawler import _trusted_openalex_handoff

    original = httpx.Response(
        302,
        headers={"location": "https://storage.example/file.pdf?signature=secret"},
        request=httpx.Request("GET", "https://content.openalex.org/works/W123.pdf"),
    )
    final = httpx.Response(
        200,
        request=httpx.Request("GET", "https://storage.example/file.pdf?signature=secret"),
        history=[original],
    )
    assert _trusted_openalex_handoff(final)


def test_external_download_redirect_without_openalex_handoff_is_not_trusted():
    from gie.crawler import _trusted_openalex_handoff

    response = httpx.Response(
        200,
        request=httpx.Request("GET", "https://storage.example/file.pdf"),
        history=[httpx.Response(
            302,
            request=httpx.Request("GET", "https://publisher.example/paper.pdf"),
        )],
    )
    assert not _trusted_openalex_handoff(response)



def test_openalex_handoff_rejects_multi_hop_redirects():
    from gie.crawler import _trusted_openalex_handoff

    first = httpx.Response(
        302,
        request=httpx.Request("GET", "https://content.openalex.org/works/W123.pdf"),
    )
    second = httpx.Response(
        302,
        request=httpx.Request("GET", "https://redirector.example/file"),
    )
    final = httpx.Response(
        200,
        request=httpx.Request("GET", "https://storage.example/file.pdf"),
        history=[first, second],
    )
    assert not _trusted_openalex_handoff(final)


def test_error_sanitizer_removes_api_keys_and_signed_url_query_strings():
    crawler = object.__new__(AcquisitionCrawler)
    message = crawler._safe_error_message(
        RuntimeError(
            "api_key=SECRET and https://storage.example/file.pdf?X-Amz-Signature=PRIVATE"
        )
    )
    assert "SECRET" not in message
    assert "PRIVATE" not in message
    assert "file.pdf" in message



@pytest.mark.asyncio
async def test_download_to_file_applies_auth_header_without_query_parameter(tmp_path):
    seen = {}

    def handler(request):
        seen["authorization"] = request.headers.get("authorization")
        seen["url"] = str(request.url)
        return httpx.Response(200, content=b"%PDF-1.7 test", request=request)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        await _crawler()._download_to_file(
            client,
            "https://content.openalex.org/works/W123.pdf",
            tmp_path / "work.part",
            headers={"Authorization": "Bearer test-secret"},
        )

    assert seen["authorization"] == "Bearer test-secret"
    assert "api_key" not in seen["url"]
    assert "test-secret" not in seen["url"]



def test_arxiv_public_pdf_endpoint_can_be_acquired_without_cc_reuse_license():
    from gie.crawler import _may_download_scholarly_full_text

    assert _may_download_scholarly_full_text(
        "arxiv_api", None, full_text_url="https://arxiv.org/pdf/2401.01234"
    )
    assert not _may_download_scholarly_full_text(
        "arxiv_api", None, full_text_url="https://evil.example/pdf/2401.01234"
    )
    assert not _may_download_scholarly_full_text(
        "arxiv_api", None, full_text_url="http://arxiv.org/pdf/2401.01234"
    )



def test_metadata_only_arxiv_preprint_can_be_reacquired():
    candidate = Candidate(
        url="https://arxiv.org/pdf/2401.01234",
        metadata={"discovery_method": "arxiv_api"},
    )
    assert _metadata_record_can_be_reacquired(candidate)


def test_arxiv_reacquisition_rejects_non_arxiv_hosts():
    candidate = Candidate(
        url="https://evil.example/pdf/2401.01234",
        metadata={"discovery_method": "arxiv_api"},
    )
    assert not _metadata_record_can_be_reacquired(candidate)
