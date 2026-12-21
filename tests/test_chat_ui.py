from scripts.chat_ui import CHAT_HTML


def test_chat_ui_uses_a_constrained_vertical_scroll_container():
    assert "height:100dvh" in CHAT_HTML
    assert "min-height:0;min-width:0;overflow-y:auto" in CHAT_HTML
    assert "overscroll-behavior:contain" in CHAT_HTML


def test_chat_ui_preserves_user_scroll_position_during_streaming():
    assert "function nearBottom()" in CHAT_HTML
    assert "function scrollToBottom(force=false)" in CHAT_HTML
    assert "const follow=nearBottom()" in CHAT_HTML
    assert "if(follow)scrollToBottom(true)" in CHAT_HTML
    assert "function renderAll(forceBottom=true)" in CHAT_HTML
    assert "renderAll(false)" in CHAT_HTML


def test_chat_ui_displays_router_and_retrieval_status_events():
    assert "event.type==='status'" in CHAT_HTML
    assert "function setAssistantStatus(status,node)" in CHAT_HTML
    assert "Searching the research corpus" not in CHAT_HTML


def test_chat_ui_startup_uses_lightweight_liveness_only():
    assert "fetch('/api/health')" in CHAT_HTML
    assert "fetch('/api/health/ready')" not in CHAT_HTML
    assert "status.rag_ready_documents" not in CHAT_HTML
    assert "research on demand" in CHAT_HTML
