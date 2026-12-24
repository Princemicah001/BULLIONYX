from pathlib import Path
from types import SimpleNamespace
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from gie.trading.ai_analyst import (
    GroqKeyPool,
    GroqOrgBudget,
    collect_groq_api_keys,
    get_groq_key_pool,
)


class FakeCompletionError(RuntimeError):
    def __init__(self, status_code):
        super().__init__("simulated provider response")
        self.status_code = status_code


class FakeCompletions:
    def __init__(self, response="READY", error=None):
        self.response = response
        self.error = error
        self.calls = 0

    def create(self, **_kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=self.response)
                )
            ]
        )


class FakeClient:
    def __init__(self, response="READY", error=None):
        self.chat = SimpleNamespace(
            completions=FakeCompletions(response=response, error=error)
        )


def _pool(tmp_path: Path, keys=None, max_concurrent=2):
    settings = SimpleNamespace(
        ai_org_max_rpm=6,
        ai_org_max_rpd=80,
        ai_org_max_tpm=6500,
        ai_org_max_tpd=180000,
    )
    active_keys = list(keys or ["single-account-credential"])
    budgets = [
        GroqOrgBudget(tmp_path / f"account-{index}.sqlite3", settings)
        for index, _key in enumerate(active_keys)
    ]
    return GroqKeyPool(
        keys=active_keys,
        base_url="https://api.groq.com/openai/v1",
        timeout=2,
        max_concurrent=max_concurrent,
        budgets=budgets,
    )


def test_single_account_probe_verifies_model_and_keeps_key_private(tmp_path):
    pool = _pool(tmp_path)
    client = FakeClient()
    pool._client = lambda _index: client

    result = pool.probe_account("openai/gpt-oss-20b")

    assert result["status"] == "ready"
    assert result["credential"] == "configured_account"
    assert result["model"] == "openai/gpt-oss-20b"
    assert client.chat.completions.calls == 1
    assert pool.budgets[0].status()["requests_last_24h"] == 1
    assert "single-account-credential" not in str(result)
    assert "single-account-credential" not in str(pool.status())


def test_probe_disables_the_configured_account_on_invalid_credentials(tmp_path):
    pool = _pool(tmp_path)
    client = FakeClient(error=FakeCompletionError(401))
    pool._client = lambda _index: client

    result = pool.probe_account("openai/gpt-oss-20b")

    assert result["status"] == "authentication_failed"
    assert pool.status()["accounts"][0]["state"] == "disabled"


def test_probe_cools_down_the_configured_account_on_rate_limit(tmp_path):
    pool = _pool(tmp_path)
    client = FakeClient(error=FakeCompletionError(429))
    pool._client = lambda _index: client

    result = pool.probe_account("openai/gpt-oss-20b")

    assert result["status"] == "rate_limited"
    assert pool.status()["accounts"][0]["state"] == "cooldown"


def test_pool_rejects_multiple_account_credentials(tmp_path):
    with pytest.raises(ValueError, match="exactly one active Groq account"):
        _pool(tmp_path, keys=["account-one-key", "account-two-key"])


def test_collection_preserves_multiple_keys_so_runtime_can_reject_them():
    settings = SimpleNamespace(
        groq_api_key="account-key-1",
        llm_api_key="",
        groq_api_key_1="account-key-2",
        groq_api_key_2="account-key-3",
        groq_api_key_3="account-key-4",
        groq_api_key_4="",
        groq_api_keys=[],
        data_dir=Path("unused-test-data"),
    )
    keys = collect_groq_api_keys(settings)

    assert keys == [
        "account-key-1",
        "account-key-2",
        "account-key-3",
        "account-key-4",
    ]
    with pytest.raises(ValueError, match="Exactly one Groq API key"):
        get_groq_key_pool(settings)


def test_legacy_single_key_remains_a_fallback():
    settings = SimpleNamespace(
        groq_api_key="",
        llm_api_key="legacy-account-key",
        groq_api_key_1="",
        groq_api_key_2="",
        groq_api_key_3="",
        groq_api_key_4="",
        groq_api_keys=[],
    )

    assert collect_groq_api_keys(settings) == ["legacy-account-key"]



def test_two_trader_tasks_can_run_concurrently_under_one_shared_budget(tmp_path):
    pool = _pool(tmp_path, max_concurrent=2)
    lock = threading.Lock()
    both_workers_entered = threading.Barrier(2, timeout=2.0)
    active = 0
    peak_active = 0

    def operation(_client):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
        try:
            # Both operations must be inside the pool at the same time. This
            # avoids relying on scheduler timing or an arbitrary sleep window.
            both_workers_entered.wait()
            time.sleep(0.02)
            return "done"
        finally:
            with lock:
                active -= 1

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(pool.call, operation, 200, "concurrency_test")
            for _ in range(2)
        ]
        assert [future.result(timeout=5) for future in futures] == ["done", "done"]

    assert peak_active == 2
    assert pool.budgets[0].status()["requests_last_24h"] == 2
