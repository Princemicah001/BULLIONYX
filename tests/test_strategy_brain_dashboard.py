from pathlib import Path


def test_strategy_radar_is_exposed_in_dashboard_and_status_contract():
    root = Path(__file__).resolve().parents[1]
    runner = (root / "gie" / "trading" / "runner.py").read_text(encoding="utf-8")
    dashboard = (root / "gie" / "trading" / "dashboard.html").read_text(encoding="utf-8")

    assert '"strategy_brain": self.strategy_brain' in runner
    assert "candidate_count" in runner
    assert "scanner_health" in runner
    assert 'id="strategyBrainStats"' in dashboard
    assert "TRIGGERED" in dashboard
    assert "ARMED" in dashboard
