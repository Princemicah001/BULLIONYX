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

def test_mock_dashboard_account_is_readable_under_mt5_demo_environment(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from gie.config import Settings
    from gie.trading.broker import BrokerError, MockBroker
    from gie.trading.dashboard import dashboard_app, reset_dashboard_state
    from gie.trading.journal import TradeJournal

    class StaleQuoteBroker(MockBroker):
        async def get_price(self, symbol: str):
            raise BrokerError("MT5 quote is stale (35000.0s old; maximum 30.0s)")

        async def get_candles(self, symbol: str, timeframe: str = "M15", count: int = 120):
            raise BrokerError("MT5 M15 candles are stale")

    settings = Settings(
        _env_file=None,
        broker_type="mt5_demo",
        mt5_server="MetaQuotes-Demo",
        mt5_symbol="XAUUSD",
        api_read_token="unit-test-read-token",
        journal_backend="sqlite",
        journal_sqlite_path=tmp_path / "dashboard-settings.db",
    )
    monkeypatch.setattr("gie.trading.dashboard.get_settings", lambda: settings)
    broker = StaleQuoteBroker()
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "dashboard-test.db",
    )
    reset_dashboard_state(broker=broker, journal=journal)
    try:
        with TestClient(
            dashboard_app,
            headers={"Authorization": "Bearer unit-test-read-token"},
        ) as client:
            assert client.get("/api/v1/account").status_code == 200
            assert client.get("/api/v1/price").status_code == 503
            assert client.get("/api/v1/candles").status_code == 503
    finally:
        reset_dashboard_state()


def test_mt5_demo_execution_guard_still_requires_real_demo_broker():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.py"
    ).read_text(encoding="utf-8")
    start = source.index("async def _require_safe_demo_writes")
    end = source.index("\n\ndef get_journal", start)
    guard = source[start:end]
    assert 'settings.broker_type != "mt5_demo"' in guard
    assert "isinstance(broker, MT5Broker)" in guard
    assert 'getattr(broker, "demo_only", False)' in guard


def test_dashboard_health_is_liveness_only_and_does_not_connect_to_mt5_or_journal(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from gie.config import Settings
    from gie.trading.dashboard import dashboard_app, reset_dashboard_state

    settings = Settings(
        _env_file=None,
        broker_type="mt5_demo",
        mt5_server="MetaQuotes-Demo",
        journal_backend="sqlite",
        journal_sqlite_path=tmp_path / "health.db",
        api_read_token="unit-test-read-token",
    )
    monkeypatch.setattr("gie.trading.dashboard.get_settings", lambda: settings)

    def must_not_be_called(*args, **kwargs):
        raise AssertionError("Liveness check must not initialise MT5 or access the journal.")

    monkeypatch.setattr("gie.trading.dashboard.get_broker", must_not_be_called)
    monkeypatch.setattr("gie.trading.dashboard.get_journal", must_not_be_called)
    reset_dashboard_state()
    try:
        with TestClient(
            dashboard_app,
            headers={"Authorization": "Bearer unit-test-read-token"},
        ) as client:
            response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["service"] == "bullionyx-dashboard"
        assert body["broker_connected"] is False
        assert body["broker_type"] == "mt5_demo"
    finally:
        reset_dashboard_state()


def test_start_autotrading_uses_accessible_slide_to_confirm_dialog():
    from pathlib import Path

    html = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.html"
    ).read_text(encoding="utf-8")

    assert 'id="startConfirmDialog"' in html
    assert 'role="dialog"' in html
    assert 'aria-modal="true"' in html
    assert 'id="startConfirmSlider"' in html
    assert 'type="range"' in html
    assert "function requestStartConfirmation()" in html
    assert "progress >= 96" in html

    start_action = html.split("async function startRunner()", 1)[1].split(
        "async function pauseRunner()", 1
    )[0]
    assert "requestStartConfirmation()" in start_action
    assert "window.confirm(" not in start_action
    assert "symbols:['XAUUSD']" in start_action

def test_dashboard_exposes_full_platform_terminate_and_mt5_session_feedback():
    html = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.html"
    ).read_text(encoding="utf-8")

    assert 'id="terminateEngineBtn"' in html
    assert "async function terminateEngine()" in html
    assert "api('/engine/terminate'" in html
    assert 'id="mt5SessionStatus"' in html
    assert 'id="startAutoBtn" onclick="startRunner()" disabled' in html
    assert "api('/connection')" in html
    assert "connection.system_linked && !connection.session_ready" in html
    assert "MT5 terminal online" in html
    assert "XAUUSD feed unavailable" in html
    assert 'id="engineSystemLog"' in html
    assert "logEngineEvent(" in html
    assert "mt5TradingReady" in html
    assert "mt5CanArmAutodriver" in html
    assert "|| !mt5CanArmAutodriver" in html
    assert "Autodrader can be armed in standby" in html
    assert "setInterval(refreshMT5Connection, 15000)" in html
    assert "window.confirm(" not in html.split("async function startRunner()", 1)[1].split(
        "async function pauseRunner()", 1
    )[0]


def test_dashboard_renders_candle_opportunities_and_strategy_rejection_diagnostics():
    html = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.html"
    ).read_text(encoding="utf-8")

    assert 'id="candleOpportunityStats"' in html
    assert 'id="candleLevelWatches"' in html
    assert 'id="candlePatternDiagnostics"' in html
    assert "function renderCandleIntelligence(report, radarHistory)" in html
    assert "api('/market/candle-intelligence')" in html
    assert "api('/strategy/radar/history?limit=100')" in html
    assert "pattern_rejection_counts" in html
    assert "CHOPPY_MID_RANGE" not in html  # rejection codes are rendered from server decisions, not hard-coded


def test_dashboard_logs_server_side_control_latency():
    source = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.py"
    ).read_text(encoding="utf-8")

    assert "async def log_dashboard_control_latency" in source
    assert "DASHBOARD CONTROL %s %s -> %s in %.1fms" in source
    assert "time.perf_counter()" in source

def test_mt5_connection_endpoint_requires_login_terminal_and_fresh_gold_data():
    source = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.py"
    ).read_text(encoding="utf-8")
    start = source.index('async def connection_status()')
    end = source.index('\n@dashboard_app.get("/api/v1/account")', start)
    route = source[start:end]

    assert "await broker.get_account()" in route
    assert "await broker.get_terminal_status()" in route
    assert "account_server_verified" in route
    assert "terminal_connected" in route
    assert "market_data_verified" in route
    assert "quote.is_stale(settings.max_tick_age_seconds)" in route
    assert 'result["autonomous_demo_enabled"]' in route
    assert 'result["ai_trader_enabled"]' in route
    assert 'result["human_approval_required"]' in route
    assert "REQUIRE_HUMAN_APPROVAL must be false for unattended execution" in route
    assert 'execution_blockers' in route
    assert 'if settings.allow_live_trading:' in route

def test_unattended_runner_rejects_required_human_approval():
    source = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.py"
    ).read_text(encoding="utf-8")
    start = source.index('@dashboard_app.post("/api/v1/runner/start")')
    end = source.index('@dashboard_app.post("/api/v1/runner/stop")', start)
    route = source[start:end]

    assert "if settings.require_human_approval:" in route
    assert "REQUIRE_HUMAN_APPROVAL=false" in route

def test_all_destructive_dashboard_actions_use_slide_confirmation_not_browser_dialogs():
    html = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.html"
    ).read_text(encoding="utf-8")

    assert "window.confirm(" not in html
    assert "window.alert(" not in html
    assert "function requestSlideConfirmation(config)" in html
    assert "function requestStartConfirmation()" in html
    assert "function requestStopConfirmation()" in html
    assert "function requestTerminateConfirmation()" in html
    assert "is-destructive" in html

    stop_action = html.split("async function stopRunner()", 1)[1].split(
        "async function terminateEngine()", 1
    )[0]
    terminate_action = html.split("async function terminateEngine()", 1)[1].split(
        "async function toggleKillSwitch()", 1
    )[0]

    assert "requestStopConfirmation()" in stop_action
    assert "requestTerminateConfirmation()" in terminate_action
    assert "window.confirm(" not in stop_action
    assert "window.confirm(" not in terminate_action


def test_chart_uses_landscape_frame_responsive_layout_and_cinema_mode():
    html = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.html"
    ).read_text(encoding="utf-8")

    assert "aspect-ratio: 1.48 / 1" in html
    assert "#chartPanel:fullscreen" in html
    assert "#chartPanel.is-cinema" in html
    assert "function exitChartCinemaFallback()" in html
    assert "navigationUI:'hide'" in html
    assert "@media (min-width: 1024px) and (max-width: 1279px)" in html
    assert "@media (max-width: 640px)" in html
    assert "env(safe-area-inset-left)" in html
    assert "height: clamp(420px, 66svh, 560px)" in html
    assert "aria-label=\"Cinema mode\"" in html


def test_launcher_stop_service_avoids_unbound_local_and_rejects_stale_connection_api():
    launcher = (
        Path(__file__).resolve().parents[1] / "launch.sh"
    ).read_text(encoding="utf-8")

    stop_service = launcher.split("stop_service() {", 1)[1].split("stop_stack() {", 1)[0]
    assert 'local name="$1"' in stop_service
    assert 'local pidfile="$PID_DIR/$name.pid"' in stop_service
    assert 'local name="$1" pidfile="$PID_DIR/$name.pid"' not in launcher
    assert 'required_fields = (' in launcher
    assert '"session_ready"' in launcher
    assert '"login_verified"' in launcher
    assert '"terminal_connected"' in launcher
    assert "Dashboard connection endpoint is outdated/incomplete" in launcher


def test_dashboard_runner_start_does_not_wait_for_live_groq_preflight():
    source = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.py"
    ).read_text(encoding="utf-8")
    start = source.index('@dashboard_app.post("/api/v1/runner/start")')
    end = source.index('@dashboard_app.post("/api/v1/runner/stop")', start)
    route = source[start:end]

    assert "await runner.decision.ai_analyst.preflight()" not in route
    assert "provider_check_deferred_to_live_analysis" in route
    assert "if not ai_analyst.configured:" in route
    assert "Groq network preflight deferred" in route
    assert "fixed-rule order fallback" in route


def test_get_broker_does_not_hold_lifecycle_lock_for_healthy_terminal():
    source = (
        Path(__file__).resolve().parents[1]
        / "gie"
        / "trading"
        / "dashboard.py"
    ).read_text(encoding="utf-8")
    start = source.index("async def get_broker()")
    end = source.index("\n\nasync def _require_expected_demo_server", start)
    function = source[start:end]

    assert "existing = _broker" in function
    assert "if await existing.is_connected():" in function
    assert function.index("return existing") < function.index("_state_lock.acquire()")


def test_runner_status_reports_calendar_pause_and_zero_ai_cycles(monkeypatch, tmp_path):
    import json

    from fastapi.testclient import TestClient

    from gie.config import Settings
    from gie.trading.broker import MockBroker
    from gie.trading.dashboard import dashboard_app, reset_dashboard_state
    from gie.trading.journal import TradeJournal

    settings = Settings(
        _env_file=None,
        broker_type="mock",
        journal_backend="sqlite",
        journal_sqlite_path=tmp_path / "runner-status.db",
        api_read_token="unit-test-read-token",
    )
    monkeypatch.setattr("gie.trading.dashboard.get_settings", lambda: settings)
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "runner-status-journal.db",
    )
    journal.set_state("ai_pause_entries", False)
    journal.set_state("ai_news_calendar_pause", {
        "active": True,
        "reason": "Official economic calendar unavailable; new entries paused.",
    })
    journal.set_state("xau_news_calendar_status", {
        "status": "degraded",
        "last_attempt_at": "2026-12-28T09:55:00+00:00",
        "last_success_at": None,
        "event_count": 0,
        "provider_results": {
            "bls": {"status": "ok"},
            "bea_full": {"status": "error", "http_status": 503},
        },
        "error": "Official calendar providers unavailable: bea_full",
    })
    journal.set_state("ai_session_status", {
        "active": True,
        "analysis_cycles": 0,
        "trades_executed": 0,
    })
    reset_dashboard_state(broker=MockBroker(), journal=journal)
    try:
        with TestClient(
            dashboard_app,
            headers={"Authorization": "Bearer unit-test-read-token"},
        ) as client:
            response = client.get("/api/v1/runner/status")
        assert response.status_code == 200
        body = response.json()
        assert body["entry_scanning_paused"] is True
        assert "calendar unavailable" in body["entry_scanning_pause_reason"].lower()
        assert body["economic_calendar"]["status"] == "degraded"
        assert body["economic_calendar"]["provider_results"]["bea_full"]["http_status"] == 503
        assert body["analysis_cycles"] == 0
    finally:
        reset_dashboard_state()


def test_autodriver_can_arm_in_standby_but_waits_for_fresh_quote_and_m1():
    root = Path(__file__).resolve().parents[1]
    html = (root / "gie" / "trading" / "dashboard.html").read_text(encoding="utf-8")
    api = (root / "gie" / "trading" / "dashboard.py").read_text(encoding="utf-8")
    runner = (root / "gie" / "trading" / "runner.py").read_text(encoding="utf-8")

    assert "market_wait_reason = None" in api
    assert "allow_stale=True" in api
    assert "runner.status.waiting_for_market_data = market_wait_reason is not None" in api
    assert "if market_wait_reason is None:" in api
    assert "waiting_for_market_data" in runner
    assert "Fresh XAUUSD M1 data unavailable" in runner
    assert "entries_enabled" in runner
    assert "spread_entry_blocked" in runner
    assert '"paused_by_spread"' in runner
    assert "spreadBlocked" in html
    assert "AUTO · SPREAD WAIT" in html
    assert "existing positions continue to be managed" in html
    assert "no position mutations until fresh data return" in html
