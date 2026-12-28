from pathlib import Path


def test_foreground_supervisor_streams_logs_and_uses_one_shutdown_path():
    root = Path(__file__).resolve().parents[1]
    launcher = (root / "launch.sh").read_text(encoding="utf-8")

    assert 'tail -n 30 -F "$LOG_DIR"/*.log &' in launcher
    assert "trap on_shutdown INT TERM EXIT" in launcher
    assert "request_supervisor_shutdown" in launcher
    assert "BULLIONYX: cleaning up any project-owned services left by an earlier launch..." in launcher
    assert "supervisor_pid_is_valid" in launcher
    assert "refusing to start a second platform instance" in launcher
    assert "wait_mt5_session" in launcher
    assert "api/v1/connection" in launcher
    assert "market-data readiness is DEGRADED" in launcher
    assert 'local mt5_readiness_degraded=false' in launcher
    assert "platform services are running in DEGRADED mode" in launcher
    assert "Start Autonomous remains disabled until fresh XAUUSD data is verified" in launcher
    assert 'wait_mt5_session "http://$DASHBOARD_CHECK_HOST:$DASHBOARD_PORT/api/v1/connection" "$expected_server" 45' in launcher
    assert 'printf \'managed\\n\' > "$postgres_pidfile"' in launcher
    assert 'stop_service postgres' in launcher
    assert 'stop_service trader' in launcher
    assert 'printf \'managed\\n\' > "$pidfile"' in launcher


def test_mt5_manager_captures_terminal_logs_and_stops_owned_process_group():
    root = Path(__file__).resolve().parents[1]
    manager = (root / "scripts" / "mt5_bridge.py").read_text(encoding="utf-8")

    assert "stdout=terminal_log" in manager
    assert "stderr=subprocess.STDOUT" in manager
    assert "def _managed_process_group_matches(" in manager
    assert "os.getpgid(process_pid) != pgid" in manager
    assert "_managed_process_group_matches(pid, expected_fragment)" in manager
    assert "os.killpg(pid,signal.SIGTERM)" in manager
    assert "os.killpg(pid,signal.SIGKILL)" in manager
    assert 'subprocess.run(\n                [wineserver, "-k"]' in manager
    assert 'TERMINAL_PID_FILE,"MT5 terminal",("terminal64.exe", "terminal.exe")' in manager
