from pathlib import Path


def test_trading_dashboard_inline_javascript_has_valid_template_literals():
    html = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.html"
    ).read_text(encoding="utf-8")

    # Escaped JS template delimiters outside a string make the whole inline
    # script fail to parse, preventing refreshAll() and WebSocket startup.
    assert "\\`" not in html
    assert "\\${" not in html
    assert "api(`/candles?timeframe=${encodeURIComponent(tf)}&count=180`)" in html
