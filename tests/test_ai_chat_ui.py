from pathlib import Path


def test_ai_console_matches_trading_backend_contract():
    html = (Path(__file__).resolve().parents[1] / "gie" / "trading" / "ai_chat.html").read_text(encoding="utf-8")
    assert "${API_ROOT}/ai/chat/history" in html
    assert "${API_ROOT}/ai/status" in html
    assert "${API_ROOT}/ai/activity" in html
    assert "context_items:atts.map" in html
    assert "typeof data.answer === 'string'" in html
    assert "await apiDelete(ENDPOINTS.history)" in html
    assert "new WebSocket(url,protocols)" in html
    assert "Image file" not in html
    assert "Approved · not executed" in html



def test_ai_console_renders_full_markdown_and_unwraps_json_answers():
    html = (Path(__file__).resolve().parents[1] / "gie" / "trading" / "ai_chat.html").read_text(encoding="utf-8")
    assert "function splitMarkdownTableRow" in html
    assert "function isMarkdownTableRule" in html
    assert "class=\"md-table\"" in html
    assert "class=\"md-code\"" in html
    assert "holder.outerHTML = renderTextBlock(block)" in html
    assert "const parseJsonObject = value =>" in html
    assert "return normalizeBackendResponse(parsed)" in html


def test_owner_chat_prompt_requires_markdown_and_live_data_honesty():
    analyst = (Path(__file__).resolve().parents[1] / "gie" / "trading" / "ai_analyst.py").read_text(encoding="utf-8")
    assert "polished, human-readable Markdown" in analyst
    assert "never as a raw" in analyst
    assert "Do not describe a live chart setup" in analyst
    assert "Claim continuous monitoring only when the autonomous runner is confirmed" in analyst


def test_dashboard_refresh_is_independent_when_market_price_is_unavailable():
    html = (Path(__file__).resolve().parents[1] / "gie" / "trading" / "dashboard.html").read_text(encoding="utf-8")
    assert "Promise.allSettled([" in html
    assert "Quote unavailable · market may be closed or data stale" in html
    assert "Stream connected · waiting for a fresh XAUUSD tick" in html
    assert "if (m.type === 'error')" in html
    assert "m.type === 'tick' && m.price" in html
    assert "m.type === 'tick' && m.runner" in html
    assert "Market stream update unavailable" in html
    assert "Live · MT5 quote stream" in html
    assert "Market stream disconnected · reconnecting" in html
    assert "const [h, acc, px, pos, props, journal, perf, run, candleReport, radarHistory] = values;" in html
    assert "renderCandleIntelligence(candleReport, radarHistory);" in html
    assert "api('/market/candle-intelligence')" in html
    assert "api('/strategy/radar/history?limit=100')" in html

    # Broker heartbeat and market-data freshness are separate states.
    error_block = html.split("if (m.type === 'error') {", 1)[1].split("return;", 1)[0]
    assert "setConnected(false)" not in error_block
    assert "chartDataStatus" not in error_block


def test_dashboard_maps_stale_broker_market_data_to_service_unavailable():
    source = (Path(__file__).resolve().parents[1] / "gie" / "trading" / "dashboard.py").read_text(encoding="utf-8")
    assert "from .broker import Broker, BrokerError, MT5Broker, create_broker, timeframe_to_minutes" in source
    assert "Fresh {sym} market data unavailable" in source
    assert "Broker {sym} {timeframe} chart history unavailable" in source

def test_chart_can_show_stale_history_without_relaxing_strategy_freshness():
    broker = (Path(__file__).resolve().parents[1] / "gie" / "trading" / "broker.py").read_text(encoding="utf-8")
    dashboard = (Path(__file__).resolve().parents[1] / "gie" / "trading" / "dashboard.py").read_text(encoding="utf-8")
    html = (Path(__file__).resolve().parents[1] / "gie" / "trading" / "dashboard.html").read_text(encoding="utf-8")

    assert "allow_stale: bool = False" in broker
    assert "latest_age > maximum_age and not allow_stale" in broker
    assert "count=bounded, allow_stale=True" in dashboard
    assert '"candle_data_stale": latest_age_seconds > live_bar_max_age' in dashboard
    assert "Historical candles · last bar" in html
    assert "Live quote unavailable · historical chart retained" in html
    assert "perf?.metadata?.equity_curve" in html
    assert "brokerReconciliation" in html
    assert "MT5 balance $" in html



def test_structured_chat_links_reject_non_http_protocols():
    html = (Path(__file__).resolve().parents[1] / "gie" / "trading" / "ai_chat.html").read_text(encoding="utf-8")
    assert "function safeHttpUrl(value)" in html
    assert "['http:', 'https:'].includes(parsed.protocol)" in html
    assert "const href = safeHttpUrl(b.url);" in html
