from types import SimpleNamespace

import httpx
import pytest

from gie.crawler import AcquisitionCrawler, DownloadTooLarge, _license_is_permissive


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
