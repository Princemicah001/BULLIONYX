from pathlib import Path
from types import SimpleNamespace

from gie.trading.ai_analyst import GroqKeyPool, GroqOrgBudget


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


def _pool(tmp_path: Path, count=4):
    settings = SimpleNamespace(
        ai_org_max_rpm=6,
        ai_org_max_rpd=80,
        ai_org_max_tpm=6500,
        ai_org_max_tpd=180000,
    )
    keys = [f"credential-{index}" for index in range(count)]
    budgets = [
        GroqOrgBudget(tmp_path / f"account-{index}.sqlite3", settings)
        for index in range(count)
    ]
    return GroqKeyPool(
        keys=keys,
        base_url="https://api.groq.com/openai/v1",
        timeout=2,
        max_concurrent=4,
        budgets=budgets,
    )


def test_probe_checks_each_independent_account_and_model(tmp_path):
    pool = _pool(tmp_path, count=4)
    clients = [FakeClient() for _ in range(4)]
    pool._client = lambda index: clients[index]

    checks = pool.probe_accounts("openai/gpt-oss-20b")

    assert [item["account"] for item in checks] == [
        "account_1", "account_2", "account_3", "account_4"
    ]
    assert all(item["status"] == "ready" for item in checks)
    assert all(client.chat.completions.calls == 1 for client in clients)
    assert all(budget.status()["requests_last_24h"] == 1 for budget in pool.budgets)
    # Credential material must never be included in diagnostics.
    assert all("credential-" not in str(item) for item in checks)
    assert all("credential-" not in str(item) for item in pool.status())


def test_probe_disables_only_an_account_with_invalid_credentials(tmp_path):
    pool = _pool(tmp_path, count=4)
    clients = [
        FakeClient(),
        FakeClient(error=FakeCompletionError(401)),
        FakeClient(),
        FakeClient(),
    ]
    pool._client = lambda index: clients[index]

    checks = pool.probe_accounts("openai/gpt-oss-20b")

    assert [item["status"] for item in checks] == [
        "ready", "authentication_failed", "ready", "ready"
    ]
    account_states = [item["state"] for item in pool.status()["accounts"]]
    assert account_states == ["ready", "disabled", "ready", "ready"]
