import asyncio

import pytest
from fastapi import HTTPException

from gie.trading import supervisor_routes


def test_terminate_engine_signals_only_verified_foreground_supervisor(monkeypatch):
    scheduled = []
    monkeypatch.setattr(supervisor_routes, "managed_supervisor_pid", lambda: 4321)
    monkeypatch.setattr(supervisor_routes, "schedule_supervisor_shutdown", scheduled.append)

    result = asyncio.run(supervisor_routes.terminate_engine())

    assert result["status"] == "terminating"
    assert result["supervisor_pid"] == 4321
    assert "dashboard" in result["scope"]
    assert "manager_owned_mt5_terminal" in result["scope"]
    assert "no forced close orders" in result["open_positions"]
    assert scheduled == [4321]


def test_terminate_engine_refuses_when_foreground_supervisor_is_missing(monkeypatch):
    monkeypatch.setattr(supervisor_routes, "managed_supervisor_pid", lambda: None)

    with pytest.raises(HTTPException) as raised:
        asyncio.run(supervisor_routes.terminate_engine())

    assert raised.value.status_code == 409
