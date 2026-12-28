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
