from __future__ import annotations

from gie import acquisition_queue


class _Result:
    def fetchall(self):
        return []


class _Connection:
    def __init__(self):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params):
        self.calls.append((sql, params))
        return _Result()


def test_claim_jobs_can_be_scoped_to_canonical_candidate_urls(monkeypatch):
    connection = _Connection()
    monkeypatch.setattr(acquisition_queue, "connect", lambda: connection)

    acquisition_queue.claim_jobs(
        11,
        canonical_urls=[
            "https://example.org/paper.pdf?utm_source=queue-test#page=2",
            "https://example.org/another.pdf",
        ],
    )

    sql, params = connection.calls[0]
    assert "canonical_url = ANY(%s)" in sql
    assert params[0] == 120
    assert params[1] == [
        "https://example.org/another.pdf",
        "https://example.org/paper.pdf",
    ]
    assert params[2] == 11


def test_claim_jobs_with_empty_scope_does_not_claim_global_jobs(monkeypatch):
    connection = _Connection()
    monkeypatch.setattr(acquisition_queue, "connect", lambda: connection)

    assert acquisition_queue.claim_jobs(10, canonical_urls=[]) == []
    assert connection.calls == []


def test_claim_jobs_without_scope_preserves_global_worker_behavior(monkeypatch):
    connection = _Connection()
    monkeypatch.setattr(acquisition_queue, "connect", lambda: connection)

    acquisition_queue.claim_jobs(5)

    sql, params = connection.calls[0]
    assert "canonical_url = ANY(%s)" not in sql
    assert params[0] == 120
    assert params[1] == 5
