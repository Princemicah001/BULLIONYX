from unittest.mock import MagicMock

from gie.trading.journal import TradeJournal


def test_sqlite_get_state_recovers_legacy_plain_text_and_empty_values(tmp_path):
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "runtime-state.db",
    )
    journal.set_state("legacy_reason", None)

    with journal._sqlite_connect() as conn:
        conn.execute(
            "UPDATE trading_runtime_state SET value=? WHERE key=?",
            ("legacy pause reason", "legacy_reason"),
        )

    assert journal.get_state("legacy_reason") == "legacy pause reason"

    with journal._sqlite_connect() as conn:
        conn.execute(
            "UPDATE trading_runtime_state SET value=? WHERE key=?",
            ("", "legacy_reason"),
        )

    assert journal.get_state("legacy_reason", "default") == "default"


def test_postgres_jsonb_string_is_returned_without_second_json_parse(monkeypatch, tmp_path):
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "postgres-adapter-state.db",
    )
    journal.backend = "postgres"

    connection = MagicMock()
    cursor = MagicMock()
    cursor.fetchone.return_value = {"value": "plain text pause reason"}
    connection.execute.return_value = cursor
    connection.__enter__.return_value = connection

    monkeypatch.setattr(journal, "_pg_connect", lambda: connection)

    assert journal.get_state("ai_risk_pause_reason") == "plain text pause reason"



def test_peak_equity_isolated_by_broker_account_and_legacy_value_is_preserved(tmp_path):
    from types import SimpleNamespace

    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "account-scoped-peak.db",
    )
    journal.set_state("peak_equity", 101471.97)

    account_1k = SimpleNamespace(
        login="8139",
        server="MetaQuotes-Demo",
        currency="USD",
    )
    first_peak = journal.update_peak_equity(1008.86, account=account_1k)

    assert first_peak == 1008.86
    first_key = journal.account_state_key("peak_equity", account_1k)
    assert journal.get_state(first_key) == 1008.86
    assert journal.get_state("peak_equity_legacy_unscoped") == 101471.97
    assert journal.get_state("peak_equity") == 1008.86

    account_other = SimpleNamespace(
        login="9999",
        server="MetaQuotes-Demo",
        currency="USD",
    )
    other_peak = journal.update_peak_equity(5000.0, account=account_other)
    other_key = journal.account_state_key("peak_equity", account_other)

    assert other_key != first_key
    assert other_peak == 5000.0
    assert journal.get_state(first_key) == 1008.86
    assert journal.get_state(other_key) == 5000.0

    # The high-water mark remains monotonic within the same account.
    assert journal.update_peak_equity(990.0, account=account_1k) == 1008.86
