from gie.utils import canonicalize_url, is_domain_allowed


def test_canonical_url_removes_tracking_parameters():
    assert canonicalize_url("https://Example.com/research/?utm_source=test&x=1#top") == "https://example.com/research?x=1"


def test_domain_allowlist_is_subdomain_aware():
    assert is_domain_allowed("https://data.bis.org/report", "bis.org")
    assert not is_domain_allowed("https://bis.org.evil.example/report", "bis.org")
