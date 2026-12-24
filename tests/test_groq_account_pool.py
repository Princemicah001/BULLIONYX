from types import SimpleNamespace

import pytest

from gie.trading.ai_analyst import (
    AITradingAnalyst,
    GroqCapacityError,
    GroqKeyPool,
    GroqOrgBudget,
    collect_groq_api_keys,
)


def _settings(tmp_path, **overrides):
    values = {
        "groq_api_key": "one-selected-account-key",
        "llm_api_key": "",
        "groq_api_key_1": "",
        "groq_api_key_2": "",
        "groq_api_key_3": "",
        "groq_api_key_4": "",
        "groq_api_keys": [],
        "llm_provider": "groq",
        "llm_model": "openai/gpt-oss-20b",
        "llm_base_url": "https://api.groq.com/openai/v1",
        "ai_llm_timeout_seconds": 3,
        "ai_max_concurrent_groq_requests": 1,
        "ai_org_max_rpm": 1,
        "ai_org_max_rpd": 3,
        "ai_org_max_tpm": 1000,
        "ai_org_max_tpd": 3000,
        "data_dir": tmp_path,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_single_selected_groq_credential_is_configured(tmp_path):
    settings = _settings(tmp_path)
    analyst = AITradingAnalyst(settings)
    assert collect_groq_api_keys(settings) == ["one-selected-account-key"]
    assert analyst.configured is True
    assert analyst.pool_status()["account_count"] == 1


def test_multiple_distinct_groq_accounts_are_rejected_not_pooled(tmp_path):
    settings = _settings(
        tmp_path,
        groq_api_key_1="account-one-key",
        groq_api_key_2="account-two-key",
    )
    analyst = AITradingAnalyst(settings)
    assert analyst.configured is False
    assert analyst.key_pool is None
    status = analyst.pool_status()
    assert status["status"] == "multi_account_pooling_disabled"
    rendered = repr(status)
    assert "account-one-key" not in rendered
    assert "account-two-key" not in rendered


def test_single_account_budget_blocks_requests_after_local_rpm_limit(tmp_path):
    budget = GroqOrgBudget(
        tmp_path / "selected-account.sqlite3",
        _settings(tmp_path),
    )
    budget.reserve(100, "first")
    with pytest.raises(GroqCapacityError):
        budget.reserve(100, "second")


def test_pool_uses_one_selected_credential_and_does_not_expose_secret(tmp_path):
    settings = _settings(tmp_path)
    budget = GroqOrgBudget(tmp_path / "selected-account.sqlite3", settings)
    pool = GroqKeyPool(
        keys=["selected-account-secret"],
        base_url=settings.llm_base_url,
        timeout=3,
        max_concurrent=1,
        budgets=[budget],
    )

    result = pool.call(
        operation=lambda _client: "model-response",
        estimated_tokens=100,
        task="unit-test",
    )
    assert result == "model-response"
    status = pool.status()
    assert status["account_count"] == 1
    assert "selected-account-secret" not in repr(status)


def test_pool_refuses_multiple_credentials(tmp_path):
    settings = _settings(tmp_path)
    budget = GroqOrgBudget(tmp_path / "selected-account.sqlite3", settings)
    with pytest.raises(ValueError, match="does not pool API keys"):
        GroqKeyPool(
            keys=["account-one-secret", "account-two-secret"],
            base_url=settings.llm_base_url,
            timeout=3,
            max_concurrent=2,
            budgets=[budget, budget],
        )



def test_successful_request_settles_estimate_to_measured_billable_usage(tmp_path):
    settings = _settings(tmp_path)
    budget = GroqOrgBudget(tmp_path / "settled-account.sqlite3", settings)
    reservation = budget.reserve(800, "trade_analysis")

    budget.settle(reservation, 175)

    assert budget.status()["estimated_tokens_last_24h"] == 175


def test_cached_prompt_tokens_are_excluded_from_local_billable_usage(tmp_path):
    settings = _settings(tmp_path)
    analyst = AITradingAnalyst(settings)
    response = SimpleNamespace(
        usage=SimpleNamespace(
            total_tokens=900,
            prompt_tokens_details=SimpleNamespace(cached_tokens=600),
        )
    )

    assert analyst.key_pool._billable_usage_tokens(response) == 300


def test_browser_search_keeps_conservative_reservation_floor(tmp_path):
    # Browser Search reserves 4,200 tokens; keep this test budget above that floor.
    settings = _settings(tmp_path, ai_org_max_tpm=5000, ai_org_max_tpd=10000)
    budget = GroqOrgBudget(tmp_path / "browser-search.sqlite3", settings)
    reservation = budget.reserve(4200, "news_research")
    budget.settle(reservation, max(900, 4200))

    assert budget.status()["estimated_tokens_last_24h"] == 4200



def test_pool_settles_measured_usage_after_successful_trade_request(tmp_path):
    settings = _settings(tmp_path)
    budget = GroqOrgBudget(tmp_path / "pool-settlement.sqlite3", settings)
    pool = GroqKeyPool(
        keys=["one-selected-account-key"],
        base_url=settings.llm_base_url,
        timeout=3,
        max_concurrent=1,
        budgets=[budget],
    )
    response = SimpleNamespace(
        usage=SimpleNamespace(
            total_tokens=900,
            prompt_tokens_details=SimpleNamespace(cached_tokens=600),
        )
    )

    result = pool.call(
        operation=lambda _client: response,
        estimated_tokens=800,
        task="trade_analysis",
    )

    assert result is response
    assert budget.status()["estimated_tokens_last_24h"] == 300


def test_pool_retains_browser_search_reservation_floor(tmp_path):
    # Browser Search reserves 4,200 tokens; keep this test budget above that floor.
    settings = _settings(tmp_path, ai_org_max_tpm=5000, ai_org_max_tpd=10000)
    budget = GroqOrgBudget(tmp_path / "pool-browser-settlement.sqlite3", settings)
    pool = GroqKeyPool(
        keys=["one-selected-account-key"],
        base_url=settings.llm_base_url,
        timeout=3,
        max_concurrent=1,
        budgets=[budget],
    )
    response = SimpleNamespace(
        usage=SimpleNamespace(
            total_tokens=900,
            prompt_tokens_details=SimpleNamespace(cached_tokens=600),
        )
    )

    pool.call(
        operation=lambda _client: response,
        estimated_tokens=4200,
        task="news_research",
    )

    assert budget.status()["estimated_tokens_last_24h"] == 4200
