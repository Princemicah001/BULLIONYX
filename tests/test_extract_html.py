from gie.extract import extract_html


LONG_TEXT = (
    "Gold demand, investment flows and central-bank purchases are important parts of the "
    "global precious-metals market. This research discusses the relationship between gold "
    "prices, monetary policy, market uncertainty and investor behaviour across several "
    "reporting periods. The findings are presented with context, methodology and data. "
) * 3


def test_html_title_prefers_article_heading_over_open_graph_branding():
    html = f"""
    <html><head>
      <title>Gold demand trends | World Gold Council</title>
      <meta property="og:title" content="World Gold Council">
      <meta name="description" content="Research on global gold demand.">
    </head><body>
      <nav>Navigation links</nav>
      <article><h1>Gold Demand Trends: Full Year 2025</h1><p>{LONG_TEXT}</p></article>
    </body></html>
    """
    text, metadata = extract_html(html, "https://example.org/gold-demand")
    assert metadata["title"] == "Gold Demand Trends: Full Year 2025"
    assert metadata["title_source"] == "h1"
    assert len(text) >= 300


def test_html_title_falls_back_to_document_title_before_og_brand():
    html = f"""
    <html><head>
      <title>Gold and real interest rates - Research Paper</title>
      <meta property="og:title" content="Research Institute">
    </head><body><article><p>{LONG_TEXT}</p></article></body></html>
    """
    _, metadata = extract_html(html, "https://example.org/paper")
    assert metadata["title"] == "Gold and real interest rates - Research Paper"
    assert metadata["title_source"] == "html_title"
