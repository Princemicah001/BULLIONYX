from pathlib import Path


def test_ai_console_matches_trading_backend_contract():
    html = (Path(__file__).resolve().parents[1] / "gie" / "trading" / "ai_chat.html").read_text(encoding="utf-8")
    assert "${API_ROOT}/ai/chat/history" in html
    assert "${API_ROOT}/ai/status" in html
    assert "${API_ROOT}/ai/activity" in html
    assert "context_items:atts.map" in html
    assert "typeof data.answer === 'string'" in html
    assert "await apiDelete(ENDPOINTS.history)" in html
    assert "new WebSocket(url)" in html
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
