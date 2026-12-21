import json
import sys
from types import SimpleNamespace

from gie import cli


def test_index_all_processes_documents_in_bounded_batches(monkeypatch, capsys):
    batches = [
        {"documents_indexed": 2, "chunks_indexed": 14, "documents_seen": 2},
        {"documents_indexed": 1, "chunks_indexed": 6, "documents_seen": 1},
    ]
    calls = []

    monkeypatch.setattr(sys, "argv", ["gie", "index", "--all", "--batch-size", "2"])
    monkeypatch.setattr(cli, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(cli, "init_db", lambda: None)

    def fake_index_documents(limit):
        calls.append(limit)
        return batches[len(calls) - 1]

    monkeypatch.setattr(cli, "index_documents", fake_index_documents)

    cli.main()

    output = capsys.readouterr().out.splitlines()
    # Progress records are compact one-line JSON; the final summary is a
    # pretty-printed object. Locate its opening brace rather than assuming a
    # fixed number of output lines.
    final_start = max(
        index for index, line in enumerate(output)
        if line.strip() == "{"
    )
    final = json.loads("\n".join(output[final_start:]))

    assert calls == [2, 2]
    assert final == {
        "index_complete": True,
        "documents_indexed": 3,
        "chunks_indexed": 20,
        "vectorized_chunks": 0,
        "documents_seen": 3,
        "batches": 2,
    }


def test_index_all_rejects_invalid_batch_size(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["gie", "index", "--all", "--batch-size", "0"])
    monkeypatch.setattr(cli, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(cli, "init_db", lambda: None)

    try:
        cli.main()
    except SystemExit as exc:
        assert "--batch-size must be between 1 and 1000" in str(exc)
    else:
        raise AssertionError("Invalid --batch-size should terminate with a clear error")
