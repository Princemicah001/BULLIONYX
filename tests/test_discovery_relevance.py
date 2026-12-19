import pytest

from gie.discovery import Candidate, DiscoveryEngine, normalize_openalex_license


def make_candidate(title, abstract="", url="https://example.org/item"):
    return Candidate(url=url, title=title, abstract=abstract)


def test_gold_and_macro_research_passes_topic_gate():
    assert DiscoveryEngine._candidate_is_relevant(
        make_candidate("Gold prices, US real yields and monetary policy")
    )


def test_macro_driver_research_passes_topic_gate():
    assert DiscoveryEngine._candidate_is_relevant(
        make_candidate("Federal Reserve monetary policy and Treasury yields")
    )


def test_unemployment_insurance_wage_records_are_excluded():
    assert not DiscoveryEngine._candidate_is_relevant(
        make_candidate("Quarterly census of employment and wages: unemployment insurance wage records")
    )


def test_generic_financial_market_paper_does_not_pass_topic_gate():
    assert not DiscoveryEngine._candidate_is_relevant(
        make_candidate("Asset returns in Chinese financial markets")
    )


def test_sitemap_relevance_does_not_accept_generic_research_slug():
    assert not DiscoveryEngine._url_looks_relevant("https://example.org/research/publications")
    assert DiscoveryEngine._url_looks_relevant("https://example.org/research/gold-market-outlook")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("cc-by", "https://creativecommons.org/licenses/by/4.0/"),
        ("https://openalex.org/licenses/cc-by", "https://creativecommons.org/licenses/by/4.0/"),
        ("cc-by-sa", "https://creativecommons.org/licenses/by-sa/4.0/"),
        ("public-domain", "https://creativecommons.org/publicdomain/zero/1.0/"),
        ("cc0", "https://creativecommons.org/publicdomain/zero/1.0/"),
    ],
)
def test_openalex_reuse_license_identifiers_normalize_to_canonical_urls(raw, expected):
    assert normalize_openalex_license(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None, "", "cc-by-nc", "cc-by-nc-nd", "cc-by-nd",
        "other-oa", "publisher-specific-oa",
        "https://openalex.org/not-a-license/cc-by",
        "https://evil.example/cc-by",
    ],
)
def test_unknown_or_restrictive_openalex_license_remains_unapproved(raw):
    assert normalize_openalex_license(raw) is None


def test_openalex_canonical_creative_commons_url_is_preserved():
    url = "https://creativecommons.org/licenses/by/4.0/"
    assert normalize_openalex_license(url) == url
