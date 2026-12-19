from gie.discovery import Candidate, DiscoveryEngine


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
