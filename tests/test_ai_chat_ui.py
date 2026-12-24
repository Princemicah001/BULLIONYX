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
