from datetime import datetime, timezone
import feedparser

from gie.news_feeds import OFFICIAL_FEEDS, parse_official_feed


def test_official_feed_parser_accepts_current_allowlisted_https_entry():
    now = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
    xml = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Test</title>
      <item><title>Federal Reserve policy announcement</title>
      <link>https://www.federalreserve.gov/newsevents/pressreleases/monetary20261224a.htm</link>
      <pubDate>Thu, 24 Dec 2026 14:00:00 GMT</pubDate></item>
    </channel></rss>"""
    records = parse_official_feed(xml, "fed_monetary", OFFICIAL_FEEDS["fed_monetary"], now=now)
    assert len(records) == 1
    assert records[0]["provider"] == "rss:fed_monetary"
    assert records[0]["metadata"]["source_tier"] == "official_primary"


def test_official_feed_parser_rejects_future_stale_and_off_domain_entries():
    now = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
    xml = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Test</title>
      <item><title>Future release</title><link>https://www.federalreserve.gov/future</link>
      <pubDate>Wed, 30 Dec 2026 14:00:00 GMT</pubDate></item>
      <item><title>Old release</title><link>https://www.federalreserve.gov/old</link>
      <pubDate>Thu, 01 Jan 2020 14:00:00 GMT</pubDate></item>
      <item><title>Imposter release</title><link>https://example.com/fake</link>
      <pubDate>Thu, 24 Dec 2026 14:00:00 GMT</pubDate></item>
    </channel></rss>"""
    records = parse_official_feed(xml, "fed_monetary", OFFICIAL_FEEDS["fed_monetary"], now=now)
    assert records == []



def test_official_macro_feed_keeps_latest_monthly_release_inside_45_day_window():
    now = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
    xml = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Test</title>
      <item><title>Latest CPI release</title>
      <link>https://www.bls.gov/news.release/archives/cpi_12102026.htm</link>
      <pubDate>Thu, 10 Dec 2026 13:00:00 GMT</pubDate></item>
    </channel></rss>"""
    records = parse_official_feed(xml, "bls_cpi", OFFICIAL_FEEDS["bls_cpi"], now=now)
    assert len(records) == 1
    assert records[0]["metadata"]["date_validation"].endswith("45d_macro_reference_window")


def test_free_central_bank_feeds_are_present_in_source_catalogue():
    assert {
        "fed_all_press", "fed_monetary", "bls_ppi", "bls_jolts",
        "bea_releases", "ecb_mid", "boj_whats_new", "boe_publications",
    }.issubset(OFFICIAL_FEEDS)
    assert OFFICIAL_FEEDS["ecb_mid"]["domain"] == "mid.ecb.europa.eu"
    assert OFFICIAL_FEEDS["boj_whats_new"]["domain"] == "www.boj.or.jp"


def test_ecb_mid_rss_accepts_only_its_publisher_domain():
    now = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
    xml = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>ECB</title>
      <item><title>ECB monetary policy communication</title>
      <link>https://mid.ecb.europa.eu/rss/press/2026/12/example.xml</link>
      <pubDate>Thu, 24 Dec 2026 14:00:00 GMT</pubDate></item>
      <item><title>Fake ECB headline</title>
      <link>https://example.com/fake</link>
      <pubDate>Thu, 24 Dec 2026 14:00:00 GMT</pubDate></item>
    </channel></rss>"""
    records = parse_official_feed(xml, "ecb_mid", OFFICIAL_FEEDS["ecb_mid"], now=now)
    assert len(records) == 1
    assert records[0]["source_domain"] == "mid.ecb.europa.eu"
