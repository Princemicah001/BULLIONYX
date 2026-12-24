from types import SimpleNamespace

import pytest

from gie.trading.ai_analyst import (
    GroqCapacityError,
    GroqKeyPool,
    GroqOrgBudget,
    collect_groq_api_keys,
)


def _limits(**overrides):
    values = {
        "ai_org_max_rpm": 1,
        "ai_org_max_rpd": 3,
        "ai_org_max_tpm": 1000,
        "ai_org_max_tpd": 3000,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_collects_four_distinct_account_keys_without_duplicates():
    settings = SimpleNamespace(
        llm_api_key="key-one",
        groq_api_key_1="key-one",
        groq_api_key_2="key-two",
        groq_api_key_3="key-three",
        groq_api_key_4="key-four",
        groq_api_keys=[],
    )
    assert collect_groq_api_keys(settings) == [
        "key-one", "key-two", "key-three", "key-four"
    ]


def test_each_separate_account_has_an_independent_quota_ledger(tmp_path):
    settings = _limits()
    account_a = GroqOrgBudget(tmp_path / "account-a.sqlite3", settings)
    account_b = GroqOrgBudget(tmp_path / "account-b.sqlite3", settings)

    account_a.reserve(100, "test")
    with pytest.raises(GroqCapacityError):
        account_a.reserve(100, "test")

    # The same organisation-level budget window in a distinct account is
    # independent; an exhausted first account must not block this account.
    reservation = account_b.reserve(100, "test")
    assert reservation > 0


def test_pool_fails_over_to_another_account_when_first_account_is_limited(tmp_path):
    settings = _limits()
    budgets = [
        GroqOrgBudget(tmp_path / "account-a.sqlite3", settings),
        GroqOrgBudget(tmp_path / "account-b.sqlite3", settings),
    ]
    budgets[0].reserve(100, "pre-fill-account-a")
    pool = GroqKeyPool(
        keys=["account-a-secret", "account-b-secret"],
        base_url="https://api.groq.com/openai/v1",
        timeout=2,
        max_concurrent=2,
        budgets=budgets,
    )

    result = pool.call(
        operation=lambda _client: "served-by-available-account",
        estimated_tokens=100,
        task="unit-test",
    )

    assert result == "served-by-available-account"
    status = pool.status()
    assert status["account_count"] == 2
    assert status["healthy_accounts"] == 1
    assert status["accounts"][0]["state"] == "cooldown"
    assert status["accounts"][1]["state"] == "ready"
    rendered = repr(status)
    assert "account-a-secret" not in rendered
    assert "account-b-secret" not in rendered


def test_org_budget_rejects_single_request_larger_than_tpm(tmp_path):
    budget = GroqOrgBudget(
        tmp_path / "account.sqlite3",
        _limits(ai_org_max_tpm=500),
    )
    with pytest.raises(GroqCapacityError):
        budget.reserve(501, "oversized-prompt")
