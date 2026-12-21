from __future__ import annotations

import json
import uuid
from dataclasses import asdict, is_dataclass
from typing import Any, Iterable

from .db import connect
from .utils import canonicalize_url

QUEUE_MAX_ATTEMPTS = 5
RETRY_BASE_SECONDS = 30
RETRY_MAX_SECONDS = 3600


def enqueue_candidates(candidates: Iterable[Any]) -> int:
    """Bulk-persist candidates without resetting terminal queue states."""
    unique: dict[str, dict[str, Any]] = {}
    for item in candidates:
        payload = asdict(item) if is_dataclass(item) else dict(item)
        url = str(payload.get("url") or "").strip()
        if not url:
            continue
        unique[canonicalize_url(url)] = payload

    if not unique:
        return 0

    parameters = [
        (
            canonical,
            json.dumps(payload, ensure_ascii=False),
            QUEUE_MAX_ATTEMPTS,
        )
        for canonical, payload in unique.items()
    ]
    with connect() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO acquisition_queue(canonical_url, candidate, status, max_attempts)
                   VALUES (%s, %s::jsonb, 'pending', %s)
                   ON CONFLICT(canonical_url) DO UPDATE
                   SET candidate=EXCLUDED.candidate, updated_at=NOW()
                   WHERE acquisition_queue.status IN ('pending','retry_wait')""",
                parameters,
            )
            return max(0, int(cur.rowcount))


def claim_jobs(
    limit: int,
    lease_minutes: int = 120,
    canonical_urls: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Atomically claim due jobs, optionally restricted to specific candidate URLs.

    The default remains a global queue claim for the harvest worker. Targeted
    acquisition workflows should pass canonical_urls so they cannot consume
    unrelated jobs that were already waiting in the shared durable queue.
    """
    if limit < 1:
        return []

    canonical_filter: list[str] | None = None
    if canonical_urls is not None:
        canonical_filter = sorted({
            canonicalize_url(str(url).strip())
            for url in canonical_urls
            if str(url).strip()
        })
        if not canonical_filter:
            return []

    token = str(uuid.uuid4())
    scope_sql = "AND canonical_url = ANY(%s)" if canonical_filter is not None else ""
    parameters: tuple[Any, ...] = (
        (lease_minutes, canonical_filter, limit, token)
        if canonical_filter is not None
        else (lease_minutes, limit, token)
    )
    with connect() as conn:
        rows = conn.execute(
            f"""WITH picked AS (
                   SELECT id
                   FROM acquisition_queue
                   WHERE (
                       (status IN ('pending','retry_wait') AND available_at <= NOW())
                       OR (status='processing' AND locked_at < NOW() - (%s * INTERVAL '1 minute'))
                   )
                   {scope_sql}
                   ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, available_at, id
                   LIMIT %s
                   FOR UPDATE SKIP LOCKED
               )
               UPDATE acquisition_queue AS q
               SET status='processing', attempts=q.attempts+1, locked_at=NOW(),
                   lock_token=%s, updated_at=NOW()
               FROM picked
               WHERE q.id=picked.id
               RETURNING q.id, q.canonical_url, q.candidate, q.attempts, q.max_attempts, q.lock_token""",
            parameters,
        ).fetchall()
    return list(rows)


def finish_job(
    job_id: int,
    *,
    outcome: str | None = None,
    error: str | None = None,
    retryable: bool = False,
    status_code: int | None = None,
    lock_token: str | None = None,
    retry_delay_seconds: float | None = None,
) -> str:
    """Complete a job or place a transient failure into exponential-backoff retry."""
    if error:
        with connect() as conn:
            row = conn.execute(
                """UPDATE acquisition_queue
                   SET status = CASE
                         WHEN %s AND attempts < max_attempts THEN 'retry_wait'
                         ELSE 'permanent_failure' END,
                       outcome=%s,
                       last_error=%s,
                       last_status_code=%s,
                       available_at = CASE
                         WHEN %s AND attempts < max_attempts
                         THEN NOW() + (
                           COALESCE(
                             %s::double precision,
                             LEAST(%s::double precision, %s::double precision * POWER(2, GREATEST(attempts-1, 0)))
                           ) * INTERVAL '1 second'
                         )
                         ELSE available_at END,
                       locked_at=NULL, lock_token=NULL, updated_at=NOW()
                   WHERE id=%s AND status='processing' AND lock_token=%s
                   RETURNING status""",
                (
                    retryable, "acquisition_error", error[:2000], status_code,
                    retryable, retry_delay_seconds, RETRY_MAX_SECONDS, RETRY_BASE_SECONDS, job_id, lock_token,
                ),
            ).fetchone()
            return str(row["status"]) if row else "missing"

    terminal = {
        "acquired": "completed",
        "downloaded_extraction_failed": "completed",
        "needs_ocr": "completed",
        "metadata_only": "metadata_only",
        "duplicate": "duplicate",
        "skipped": "skipped",
    }
    status = terminal.get(outcome or "", "skipped")
    with connect() as conn:
        row = conn.execute(
            """UPDATE acquisition_queue
               SET status=%s, outcome=%s, last_error=NULL, last_status_code=%s,
                   locked_at=NULL, lock_token=NULL, updated_at=NOW()
               WHERE id=%s AND status='processing' AND lock_token=%s RETURNING status""",
            (status, outcome, status_code, job_id, lock_token),
        ).fetchone()
        return str(row["status"]) if row else "missing"


def retry_permanent_failures(limit: int | None = None) -> int:
    """Return exhausted transient jobs to the queue for an operator-approved retry."""
    with connect() as conn:
        if limit is None:
            row = conn.execute(
                """WITH retried AS (
                       UPDATE acquisition_queue
                       SET status='pending', attempts=0, available_at=NOW(),
                           locked_at=NULL, lock_token=NULL, last_error=NULL,
                           last_status_code=NULL, outcome='operator_requeued',
                           updated_at=NOW()
                       WHERE status='permanent_failure'
                       RETURNING id
                   )
                   SELECT COUNT(*) AS count FROM retried"""
            ).fetchone()
        else:
            row = conn.execute(
                """WITH picked AS (
                       SELECT id FROM acquisition_queue
                       WHERE status='permanent_failure'
                       ORDER BY updated_at, id
                       LIMIT %s
                       FOR UPDATE SKIP LOCKED
                   ), retried AS (
                       UPDATE acquisition_queue q
                       SET status='pending', attempts=0, available_at=NOW(),
                           locked_at=NULL, lock_token=NULL, last_error=NULL,
                           last_status_code=NULL, outcome='operator_requeued',
                           updated_at=NOW()
                       FROM picked
                       WHERE q.id=picked.id
                       RETURNING q.id
                   )
                   SELECT COUNT(*) AS count FROM retried""",
                (max(1, int(limit)),),
            ).fetchone()
    return int(row["count"]) if row else 0


def queue_stats() -> dict[str, int]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT status, COUNT(*) AS count
               FROM acquisition_queue GROUP BY status"""
        ).fetchall()
        due = conn.execute(
            """SELECT COUNT(*) AS count FROM acquisition_queue
               WHERE status='retry_wait' AND available_at <= NOW()"""
        ).fetchone()
    result = {str(row["status"]): int(row["count"]) for row in rows}
    result["total"] = sum(result.values())
    result["retry_due"] = int(due["count"])
    for key in ("pending", "processing", "retry_wait", "completed",
                "metadata_only", "duplicate", "skipped", "permanent_failure"):
        result.setdefault(key, 0)
    return result
