from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

import psycopg
from pgvector import Vector
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row

from .config import get_settings
from .rerank import reciprocal_rank_fusion
from .rights import validate_rights_decision
from .search import query_requests_single_document_detail

log = logging.getLogger(__name__)

RIGHTS_APPROVED = {
    "approved_internal_indexing",
    "public_domain",
    "open_license_verified",
    "permission_granted",
}
RIGHTS_STATES = RIGHTS_APPROVED | {"pending_human_review", "blocked"}


def connect() -> psycopg.Connection:
    """Open a DB connection and register pgvector.

    init_db() creates the vector extension using a raw connection first, so a
    brand-new installation does not fail while register_vector looks for the
    not-yet-created PostgreSQL type.
    """
    last_error: Exception | None = None
    for attempt in range(8):
        try:
            conn = psycopg.connect(
                get_settings().database_url,
                row_factory=dict_row,
                connect_timeout=5,
            )
            try:
                register_vector(conn)
            except Exception:
                conn.close()
                raise
            return conn
        except psycopg.OperationalError as exc:
            last_error = exc
            if attempt == 7:
                break
            time.sleep(min(1.5 * (attempt + 1), 6.0))
    raise RuntimeError(f"Could not connect to PostgreSQL after retries: {last_error}") from last_error


def init_db() -> None:
    dimension = get_settings().embedding_dimension
    if not 8 <= dimension <= 4096:
        raise ValueError("Embedding dimension must be between 8 and 4096")

    # Create pgvector before any application connection attempts to register it.
    with psycopg.connect(get_settings().database_url, connect_timeout=5) as raw_conn:
        raw_conn.execute("CREATE EXTENSION IF NOT EXISTS vector")

    statements = [
        """CREATE TABLE IF NOT EXISTS sources (
            id BIGSERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            base_url TEXT NOT NULL,
            domain TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'general',
            trust_tier TEXT NOT NULL DEFAULT 'C2',
            authority_base DOUBLE PRECISION NOT NULL DEFAULT 55,
            access_mode TEXT NOT NULL DEFAULT 'seed_only',
            notes TEXT,
            is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(domain)
        )""",
        """CREATE TABLE IF NOT EXISTS documents (
            id UUID PRIMARY KEY,
            source_id BIGINT REFERENCES sources(id),
            title TEXT NOT NULL,
            canonical_url TEXT NOT NULL UNIQUE,
            original_url TEXT NOT NULL,
            author TEXT,
            published_at DATE,
            discovered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            downloaded_at TIMESTAMPTZ,
            content_type TEXT,
            document_type TEXT,
            file_path TEXT,
            text_path TEXT,
            sha256 TEXT UNIQUE,
            extracted_text TEXT,
            abstract TEXT,
            doi TEXT,
            licence_url TEXT,
            open_access BOOLEAN NOT NULL DEFAULT FALSE,
            status TEXT NOT NULL DEFAULT 'discovered',
            score_total DOUBLE PRECISION,
            score_band TEXT,
            score_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            human_decision TEXT,
            human_score DOUBLE PRECISION,
            human_notes TEXT,
            indexed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        f"""CREATE TABLE IF NOT EXISTS chunks (
            id BIGSERIAL PRIMARY KEY,
            document_id UUID NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            chunk_index INTEGER NOT NULL,
            heading TEXT,
            content TEXT NOT NULL,
            search_text TEXT NOT NULL,
            approx_tokens INTEGER NOT NULL DEFAULT 0,
            embedding vector({dimension}),
            metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(document_id, chunk_index)
        )""",
        """CREATE TABLE IF NOT EXISTS acquisition_queue (
            id BIGSERIAL PRIMARY KEY,
            canonical_url TEXT NOT NULL UNIQUE,
            candidate JSONB NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            outcome TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 5,
            available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            locked_at TIMESTAMPTZ,
            lock_token TEXT,
            last_error TEXT,
            last_status_code INTEGER,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        "CREATE INDEX IF NOT EXISTS idx_acquisition_queue_ready ON acquisition_queue(status, available_at, id)",
        "CREATE INDEX IF NOT EXISTS idx_acquisition_queue_lease ON acquisition_queue(status, locked_at)",
        "ALTER TABLE documents ADD COLUMN IF NOT EXISTS curation_decision TEXT",
        "ALTER TABLE documents ADD COLUMN IF NOT EXISTS curation_method TEXT",
        "ALTER TABLE documents ADD COLUMN IF NOT EXISTS curation_notes TEXT",
        "ALTER TABLE documents ADD COLUMN IF NOT EXISTS curation_decided_at TIMESTAMPTZ",
        "ALTER TABLE chunks ADD COLUMN IF NOT EXISTS search_text TEXT",
        "UPDATE chunks SET search_text=content WHERE search_text IS NULL",
        "ALTER TABLE chunks ALTER COLUMN search_text SET NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_documents_score ON documents(score_total DESC)",
        "CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status)",
        "CREATE INDEX IF NOT EXISTS idx_documents_published ON documents(published_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_documents_metadata ON documents USING GIN(metadata)",
        "CREATE INDEX IF NOT EXISTS idx_documents_human_decision ON documents(human_decision)",
        "CREATE INDEX IF NOT EXISTS idx_chunks_document ON chunks(document_id)",
        "CREATE INDEX IF NOT EXISTS idx_chunks_fts ON chunks USING GIN(to_tsvector('english', search_text))",
        "CREATE INDEX IF NOT EXISTS idx_chunks_embedding ON chunks USING hnsw (embedding vector_cosine_ops)",
        """CREATE TABLE IF NOT EXISTS market_observations (
            id BIGSERIAL PRIMARY KEY,
            provider TEXT NOT NULL,
            series_id TEXT NOT NULL,
            observed_at TIMESTAMPTZ NOT NULL,
            value DOUBLE PRECISION,
            open DOUBLE PRECISION,
            high DOUBLE PRECISION,
            low DOUBLE PRECISION,
            close DOUBLE PRECISION,
            volume DOUBLE PRECISION,
            unit TEXT,
            frequency TEXT,
            source_url TEXT NOT NULL,
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            retrieved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(provider, series_id, observed_at)
        )""",
        """CREATE TABLE IF NOT EXISTS market_news (
            id BIGSERIAL PRIMARY KEY,
            provider TEXT NOT NULL,
            external_id TEXT NOT NULL,
            url TEXT NOT NULL,
            title TEXT NOT NULL,
            published_at TIMESTAMPTZ NOT NULL,
            source_domain TEXT,
            language TEXT,
            tone DOUBLE PRECISION,
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            retrieved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(provider, url)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_market_observations_series_time ON market_observations(provider, series_id, observed_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_market_news_published ON market_news(published_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_market_news_domain ON market_news(source_domain)",
    ]
    with connect() as conn:
        with conn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)
    log.info("Database schema ready (embedding dimension=%s)", dimension)


def upsert_source(source: dict[str, Any]) -> int:
    with connect() as conn:
        row = conn.execute(
            """INSERT INTO sources(name, base_url, domain, category, trust_tier, authority_base, access_mode, notes)
               VALUES (%(name)s,%(base_url)s,%(domain)s,%(category)s,%(trust_tier)s,%(authority_base)s,%(access_mode)s,%(notes)s)
               ON CONFLICT(domain) DO UPDATE SET name=EXCLUDED.name, base_url=EXCLUDED.base_url,
                 category=EXCLUDED.category, trust_tier=EXCLUDED.trust_tier,
                 authority_base=EXCLUDED.authority_base, access_mode=EXCLUDED.access_mode,
                 notes=EXCLUDED.notes, updated_at=NOW() RETURNING id""",
            source,
        ).fetchone()
        return int(row["id"])


def source_id_for_domain(domain: str) -> int | None:
    with connect() as conn:
        row = conn.execute("SELECT id FROM sources WHERE domain=%s", (domain,)).fetchone()
        return int(row["id"]) if row else None


def insert_or_update_document(doc: dict[str, Any]) -> str:
    with connect() as conn:
        row = conn.execute(
            """INSERT INTO documents(
                id, source_id, title, canonical_url, original_url, author, published_at,
                content_type, document_type, file_path, text_path, sha256, extracted_text,
                abstract, doi, licence_url, open_access, status, score_total, score_band,
                score_json, metadata, downloaded_at
            ) VALUES (
                %(id)s,%(source_id)s,%(title)s,%(canonical_url)s,%(original_url)s,%(author)s,%(published_at)s,
                %(content_type)s,%(document_type)s,%(file_path)s,%(text_path)s,%(sha256)s,%(extracted_text)s,
                %(abstract)s,%(doi)s,%(licence_url)s,%(open_access)s,%(status)s,%(score_total)s,%(score_band)s,
                %(score_json)s::jsonb,%(metadata)s::jsonb,%(downloaded_at)s
            ) ON CONFLICT(canonical_url) DO UPDATE SET
                title=COALESCE(NULLIF(EXCLUDED.title,''), documents.title),
                author=COALESCE(EXCLUDED.author, documents.author),
                published_at=COALESCE(EXCLUDED.published_at, documents.published_at),
                content_type=COALESCE(EXCLUDED.content_type, documents.content_type),
                document_type=COALESCE(EXCLUDED.document_type, documents.document_type),
                file_path=COALESCE(EXCLUDED.file_path, documents.file_path),
                text_path=COALESCE(EXCLUDED.text_path, documents.text_path),
                sha256=COALESCE(EXCLUDED.sha256, documents.sha256),
                extracted_text=COALESCE(EXCLUDED.extracted_text, documents.extracted_text),
                abstract=COALESCE(EXCLUDED.abstract, documents.abstract),
                doi=COALESCE(EXCLUDED.doi, documents.doi),
                licence_url=COALESCE(EXCLUDED.licence_url, documents.licence_url),
                open_access=documents.open_access OR EXCLUDED.open_access,
                status=EXCLUDED.status, score_total=EXCLUDED.score_total,
                score_band=EXCLUDED.score_band, score_json=EXCLUDED.score_json,
                metadata=documents.metadata || EXCLUDED.metadata,
                downloaded_at=COALESCE(EXCLUDED.downloaded_at, documents.downloaded_at), updated_at=NOW()
            RETURNING id""",
            {**doc, "score_json": json.dumps(doc.get("score_json", {})), "metadata": json.dumps(doc.get("metadata", {}))},
        ).fetchone()
        return str(row["id"])


def update_human_review(canonical_url: str, decision: str | None, score: float | None, notes: str | None) -> bool:
    allowed = {None, "accept", "review", "reject", "quarantine"}
    if decision not in allowed:
        raise ValueError(f"human_decision must be one of {allowed}")
    if score is not None and not 0 <= score <= 100:
        raise ValueError("human_score must be between 0 and 100")
    with connect() as conn:
        cur = conn.execute(
            "UPDATE documents SET human_decision=%s, human_score=%s, human_notes=%s, updated_at=NOW() WHERE canonical_url=%s",
            (decision, score, notes, canonical_url),
        )
        return cur.rowcount > 0


def update_rights_review(
    canonical_url: str,
    rights_review: str,
    rights_notes: str | None = None,
    evidence_url: str | None = None,
    evidence_license_url: str | None = None,
    reviewed_by: str | None = None,
) -> bool:
    """Store a rights decision with an auditable evidence trail.

    Cleared states require a public HTTPS evidence URL and a reviewer note.
    An open-license decision additionally requires the exact licence URL.
    This validates evidence presence, not the legal correctness of the decision.
    """
    if rights_review not in RIGHTS_STATES:
        raise ValueError(f"rights_review must be one of {sorted(RIGHTS_STATES)}")

    validate_rights_decision(
        rights_review,
        rights_notes,
        evidence_url,
        evidence_license_url,
    )

    payload = {
        "rights_review": rights_review,
        "rights_reviewed_at": datetime.now(timezone.utc).isoformat(),
    }
    if rights_notes:
        payload["rights_notes"] = rights_notes.strip()
    if evidence_url:
        payload["rights_evidence_url"] = evidence_url.strip()
    if evidence_license_url:
        payload["rights_evidence_license_url"] = evidence_license_url.strip()
    if reviewed_by:
        payload["rights_reviewed_by"] = reviewed_by.strip()

    with connect() as conn:
        cur = conn.execute(
            """UPDATE documents
               SET metadata = metadata || %s::jsonb,
                   updated_at=NOW()
               WHERE canonical_url=%s""",
            (json.dumps(payload), canonical_url),
        )
        return cur.rowcount > 0


def save_chunks(document_id: str, chunks: list[dict[str, Any]]) -> int:
    with connect() as conn:
        conn.execute("DELETE FROM chunks WHERE document_id=%s", (document_id,))
        for item in chunks:
            embedding = item.get("embedding")
            conn.execute(
                """INSERT INTO chunks(document_id, chunk_index, heading, content, search_text, approx_tokens, embedding, metadata)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                (document_id, item["index"], item.get("heading"), item["content"], item.get("search_text", item["content"]),
                 item.get("approx_tokens", 0), Vector(embedding) if embedding is not None else None,
                 json.dumps(item.get("metadata", {}))),
            )
        conn.execute("UPDATE documents SET indexed_at=NOW(), status='indexed', updated_at=NOW() WHERE id=%s", (document_id,))
    return len(chunks)


def chunks_for_embedding(
    model: str,
    dimensions: int | None = None,
    limit: int = 64,
) -> list[dict[str, Any]]:
    """Read chunks missing a vector for the exact model/dimension pair."""
    limit = max(1, min(int(limit), 512))
    expected_dimensions = int(dimensions or get_settings().embedding_dimension)
    with connect() as conn:
        return list(conn.execute(
            """SELECT c.id, c.search_text
                 FROM chunks c
                 JOIN documents d ON d.id = c.document_id
                WHERE d.status = 'indexed'
                  AND COALESCE(d.content_type, '') <> 'duplicate_reference'
                  AND (
                    c.embedding IS NULL
                    OR COALESCE(c.metadata->>'embedding_model', '') <> %s
                    OR COALESCE(c.metadata->>'embedding_dimensions', '') <> %s
                  )
                ORDER BY c.id
                LIMIT %s""",
            (str(model), str(expected_dimensions), limit),
        ).fetchall())


def update_chunk_embeddings(items: list[dict[str, Any]], model: str) -> int:
    """Persist vectors and model provenance after validating configured dimensions."""
    if not items:
        return 0
    expected_dimension = int(get_settings().embedding_dimension)
    with connect() as conn:
        for item in items:
            vector = item.get("embedding")
            if vector is None or len(vector) != expected_dimension:
                raise ValueError(
                    f"Chunk {item.get('id')} has an invalid embedding dimension; "
                    f"expected {expected_dimension}."
                )
            conn.execute(
                """UPDATE chunks
                      SET embedding=%s,
                          metadata=metadata || %s::jsonb
                    WHERE id=%s""",
                (
                    Vector(vector),
                    json.dumps({
                        "embedding_model": str(model),
                        "embedding_dimensions": expected_dimension,
                    }),
                    int(item["id"]),
                ),
            )
    return len(items)



def get_document_by_url(url: str) -> dict[str, Any] | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM documents WHERE canonical_url=%s", (url,)).fetchone()


def list_documents(limit: int = 100, status: str | None = None) -> list[dict[str, Any]]:
    with connect() as conn:
        if status:
            rows = conn.execute(
                """SELECT id,title,canonical_url,status,score_total,score_band,published_at,source_id,
                          human_decision, metadata->>'rights_review' AS rights_review
                   FROM documents WHERE status=%s ORDER BY score_total DESC NULLS LAST LIMIT %s""",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT id,title,canonical_url,status,score_total,score_band,published_at,source_id,
                          human_decision, metadata->>'rights_review' AS rights_review
                   FROM documents ORDER BY score_total DESC NULLS LAST LIMIT %s""",
                (limit,),
            ).fetchall()
        return list(rows)


def _search_filters(filters: dict[str, Any] | None) -> tuple[str, list[Any]]:
    """Build a constrained SQL filter fragment from an allowlisted filter map."""
    filters = filters or {}
    clauses: list[str] = []
    params: list[Any] = []
    if filters.get("published_after"):
        clauses.append("d.published_at >= %s")
        params.append(filters["published_after"])
    if filters.get("published_before"):
        clauses.append("d.published_at <= %s")
        params.append(filters["published_before"])
    if filters.get("document_types"):
        values = [str(v) for v in filters["document_types"] if str(v).strip()]
        if values:
            clauses.append("d.document_type = ANY(%s)")
            params.append(values)
    if filters.get("min_document_score") is not None:
        clauses.append("COALESCE(d.score_total, 0) >= %s")
        params.append(float(filters["min_document_score"]))
    suffix = " AND " + " AND ".join(clauses) if clauses else ""
    return suffix, params


def search_chunks(
    query: str,
    embedding: list[float],
    top_k: int = 8,
    filters: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Hybrid search across indexed, non-duplicate corpus passages.

    Source-quality and review fields remain attached to each result as provenance.
    Vector and lexical candidate lists are ranked independently, then fused.
    """
    if not query or not query.strip():
        return []
    top_k = max(1, min(int(top_k), 50))
    candidate_limit = min(max(top_k * 8, 40), 240)
    filter_sql, filter_params = _search_filters(filters)
    embedding_settings = get_settings()
    embedding_model = str(embedding_settings.embedding_model)
    embedding_dimensions = str(embedding_settings.embedding_dimension)
    # All indexed, non-duplicate passages are lexically searchable. Dense
    # ranking is restricted to vectors created by the exact configured model.
    # Source-quality and review fields remain provenance metadata, not access gates.
    eligible = """d.status='indexed'
        AND COALESCE(d.content_type, '') <> 'duplicate_reference'"""
    select_fields = """c.id, c.document_id, c.chunk_index, c.heading, c.content, c.approx_tokens,
        COALESCE(NULLIF(BTRIM(d.title), ''), d.canonical_url) AS title,
        d.canonical_url, d.original_url, d.author, d.published_at, d.doi,
        d.document_type, d.content_type, d.score_total, d.score_band, d.human_score,
        d.metadata->>'source_name' AS source_name,
        d.metadata->>'source_category' AS source_category,
        d.metadata->>'trust_tier' AS trust_tier,
        d.metadata->>'rights_review' AS rights_review,
        c.metadata->>'evidence_scope' AS evidence_scope,
        COALESCE(d.metadata->>'source_domain', split_part(split_part(d.canonical_url, '/', 3), ':', 1)) AS source_domain"""

    with connect() as conn:
        # Increase HNSW search breadth for better recall on modest local corpora.
        conn.execute("SET LOCAL hnsw.ef_search = 100")
        vector_rows = conn.execute(
            f"""SELECT {select_fields}, (1 - (c.embedding <=> %s)) AS vector_score
                FROM chunks c JOIN documents d ON d.id=c.document_id
                WHERE {eligible}
                  AND c.embedding IS NOT NULL
                  AND c.metadata->>'embedding_model' = %s
                  AND c.metadata->>'embedding_dimensions' = %s
                  {filter_sql}
                ORDER BY c.embedding <=> %s LIMIT %s""",
            [Vector(embedding), embedding_model, embedding_dimensions, *filter_params, Vector(embedding), candidate_limit],
        ).fetchall()
        lexical_rows = conn.execute(
            f"""SELECT {select_fields},
                       ts_rank_cd(to_tsvector('english', c.search_text), websearch_to_tsquery('english', %s)) AS text_score
                FROM chunks c JOIN documents d ON d.id=c.document_id
                WHERE {eligible} AND to_tsvector('english', c.search_text) @@ websearch_to_tsquery('english', %s)
                  {filter_sql}
                ORDER BY text_score DESC LIMIT %s""",
            [query, query, *filter_params, candidate_limit],
        ).fetchall()

    ordered = reciprocal_rank_fusion(
        vector_rows,
        lexical_rows,
        k=max(1, int(get_settings().rag_fusion_k)),
        vector_weight=max(0.0, float(get_settings().rag_vector_weight)),
        text_weight=max(0.0, float(get_settings().rag_text_weight)),
    )
    # Avoid returning eight nearly identical passages from one document/domain.
    per_document: dict[str, int] = {}
    per_domain: dict[str, int] = {}
    output: list[dict[str, Any]] = []
    max_per_document = int(get_settings().rag_max_per_document)
    max_per_domain = int(get_settings().rag_max_per_domain)
    # A question explicitly about one paper often needs several separate
    # passages (method, tests, sample size, coefficient table) from that paper.
    if query_requests_single_document_detail(query):
        max_per_document = max(max_per_document, 4)
    for item in ordered:
        document_id = str(item["document_id"])
        domain = (item.get("source_domain") or "unknown").lower()
        if per_document.get(document_id, 0) >= max_per_document:
            continue
        if per_domain.get(domain, 0) >= max_per_domain:
            continue
        per_document[document_id] = per_document.get(document_id, 0) + 1
        per_domain[domain] = per_domain.get(domain, 0) + 1
        output.append(item)
        if len(output) >= top_k:
            break
    return output


def stats() -> dict[str, Any]:
    settings = get_settings()
    embedding_model = str(settings.embedding_model)
    embedding_dimensions = str(settings.embedding_dimension)
    with connect() as conn:
        row = conn.execute(
            """SELECT
                (SELECT COUNT(*) FROM sources WHERE is_enabled) AS sources,
                (SELECT COUNT(*) FROM documents) AS documents,
                (SELECT COUNT(DISTINCT sha256) FROM documents
                    WHERE content_type='application/pdf' AND file_path IS NOT NULL
                      AND sha256 IS NOT NULL AND status <> 'duplicate'
                      AND COALESCE(metadata->>'pdf_validation','legacy_unverified') <> 'failed') AS pdfs_acquired,
                (SELECT COUNT(*) FROM documents WHERE status IN ('downloaded','extracted','scored','indexed')) AS processed,
                (SELECT COUNT(*) FROM documents WHERE status='indexed') AS indexed,
                (SELECT COUNT(*) FROM chunks) AS chunks,
                (SELECT COUNT(*) FROM chunks
                    WHERE embedding IS NOT NULL
                      AND metadata->>'embedding_model' = %s
                      AND metadata->>'embedding_dimensions' = %s) AS vectorized_chunks,
                (SELECT COUNT(*) FROM chunks
                    WHERE embedding IS NULL
                       OR COALESCE(metadata->>'embedding_model', '') <> %s
                       OR COALESCE(metadata->>'embedding_dimensions', '') <> %s) AS chunks_needing_embeddings,
                (SELECT COUNT(*) FROM chunks WHERE embedding IS NULL) AS chunks_missing_embeddings,
                (SELECT COUNT(*) FROM documents WHERE human_decision IS NULL) AS awaiting_review,
                (SELECT COUNT(*) FROM documents WHERE human_decision IS NULL) AS awaiting_human_review,
                (SELECT COUNT(*) FROM documents WHERE curation_decision IS NOT NULL) AS quality_triaged,
                (SELECT COUNT(*) FROM documents WHERE curation_decision='accept') AS auto_quality_accepted,
                (SELECT COUNT(*) FROM documents WHERE status IN ('error','failed')) AS errors,
                (SELECT COUNT(*) FROM documents WHERE status='needs_ocr') AS needs_ocr,
                (SELECT COUNT(*) FROM documents WHERE status='failed') AS failed,
                (SELECT COUNT(*) FROM documents WHERE status='duplicate') AS duplicates,
                (SELECT COUNT(*) FROM documents WHERE content_type='metadata_only') AS metadata_only,
                (SELECT COUNT(*) FROM documents WHERE
                    COALESCE(metadata->>'rights_review','pending_human_review') NOT IN
                    ('approved_internal_indexing','public_domain','open_license_verified','permission_granted','blocked')
                    OR (
                        metadata->>'rights_review' IN
                        ('approved_internal_indexing','public_domain','open_license_verified','permission_granted')
                        AND COALESCE(metadata->>'rights_evidence_url', '') NOT LIKE 'https://%%'
                    )) AS rights_pending,
                (SELECT COUNT(*) FROM documents WHERE human_decision='accept') AS human_accepted,
                (SELECT COUNT(*) FROM documents WHERE metadata->>'rights_review' IN
                    ('approved_internal_indexing','public_domain','open_license_verified','permission_granted')
                    AND metadata->>'rights_evidence_url' LIKE 'https://%%') AS rights_cleared,
                (SELECT COUNT(*) FROM documents WHERE metadata->>'rights_review' IN
                    ('approved_internal_indexing','public_domain','open_license_verified','permission_granted')
                    AND COALESCE(metadata->>'rights_evidence_url', '') NOT LIKE 'https://%%') AS rights_flags_missing_evidence,
                (SELECT COUNT(*) FROM documents d
                    WHERE d.status <> 'duplicate'
                      AND COALESCE(d.content_type, '') <> 'duplicate_reference'
                      AND NULLIF(BTRIM(d.canonical_url), '') IS NOT NULL
                 ) AS documents_in_index_catalogue,
                 (SELECT COUNT(*) FROM documents d
                    WHERE d.status <> 'duplicate'
                      AND COALESCE(d.content_type, '') <> 'duplicate_reference'
                      AND NULLIF(BTRIM(d.canonical_url), '') IS NOT NULL
                      AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.document_id=d.id)
                 ) AS documents_waiting_for_index,
                 (SELECT COUNT(*) FROM documents d WHERE d.status='indexed'
                    AND EXISTS (SELECT 1 FROM chunks c WHERE c.document_id=d.id)
                 ) AS rag_ready_documents""",
            (embedding_model, embedding_dimensions, embedding_model, embedding_dimensions),
        ).fetchone()
        return dict(row)


def existing_hash(sha256: str) -> dict[str, Any] | None:
    with connect() as conn:
        return conn.execute("SELECT id,canonical_url,title FROM documents WHERE sha256=%s", (sha256,)).fetchone()


def update_document_status(document_id: str, status: str, **fields: Any) -> None:
    allowed = {"file_path", "text_path", "sha256", "extracted_text", "content_type", "score_total", "score_band", "score_json", "metadata", "downloaded_at", "abstract", "author", "published_at", "doi", "licence_url", "open_access"}
    if not set(fields).issubset(allowed):
        raise ValueError(f"Unsupported document update fields: {set(fields) - allowed}")
    assignments = ["status=%s", "updated_at=NOW()"]
    values: list[Any] = [status]
    for key, value in fields.items():
        if key in {"score_json", "metadata"}:
            assignments.append(f"{key}=%s::jsonb")
            values.append(json.dumps(value))
        else:
            assignments.append(f"{key}=%s")
            values.append(value)
    values.append(document_id)
    with connect() as conn:
        conn.execute(f"UPDATE documents SET {', '.join(assignments)} WHERE id=%s", values)


def document_by_id(document_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM documents WHERE id=%s", (document_id,)).fetchone()


def docs_for_index(limit: int = 100) -> list[dict[str, Any]]:
    """Return all non-duplicate records with a canonical URL not yet represented by chunks.

    Full text and abstracts are preferred. Records with neither are represented
    by bibliographic metadata, with their evidence scope labelled accordingly.
    Source and review fields remain attached as provenance, not access gates.
    """
    with connect() as conn:
        return list(conn.execute(
            """SELECT id,COALESCE(NULLIF(BTRIM(d.title), ''), d.canonical_url) AS title,
                      canonical_url,author,published_at,extracted_text,abstract,
                      CASE
                        WHEN length(btrim(COALESCE(extracted_text, ''))) >= 150
                          THEN extracted_text
                        WHEN NULLIF(BTRIM(abstract), '') IS NOT NULL
                          THEN abstract
                        ELSE concat_ws(E'\\n',
                          'Title: ' || COALESCE(NULLIF(BTRIM(d.title), ''), d.canonical_url),
                          CASE WHEN author IS NOT NULL AND author <> '' THEN 'Author: ' || author END,
                          CASE WHEN doi IS NOT NULL AND doi <> '' THEN 'DOI: ' || doi END,
                          CASE WHEN published_at IS NOT NULL THEN 'Published: ' || published_at::text END,
                          CASE WHEN metadata->>'source_name' IS NOT NULL THEN 'Source: ' || (metadata->>'source_name') END,
                          CASE WHEN extracted_text IS NOT NULL AND extracted_text <> ''
                            THEN 'Short/partial extraction: ' || extracted_text END
                        )
                      END AS index_text,
                      CASE
                        WHEN length(btrim(COALESCE(extracted_text, ''))) >= 150 THEN 'full_text'
                        WHEN NULLIF(BTRIM(abstract), '') IS NOT NULL THEN 'abstract_only'
                        ELSE 'metadata_only'
                      END AS index_scope,
                      metadata,score_total,human_decision,curation_decision,document_type,content_type
                 FROM documents d
                WHERE d.status <> 'duplicate'
                  AND COALESCE(d.content_type, '') <> 'duplicate_reference'
                  AND NULLIF(BTRIM(d.canonical_url), '') IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.document_id=d.id)
                ORDER BY CASE
                           WHEN length(btrim(COALESCE(d.extracted_text, ''))) >= 150 THEN 0
                           WHEN NULLIF(BTRIM(d.abstract), '') IS NOT NULL THEN 1
                           ELSE 2
                         END,
                         COALESCE(d.score_total, 0) DESC
                LIMIT %s""",
            (limit,),
        ).fetchall())



def search_chunks_for_doi(
    doi: str,
    query: str,
    top_k: int = 8,
    filters: dict[str, Any] | None = None,
    query_embedding: list[float] | None = None,
) -> list[dict[str, Any]]:
    """Resolve a DOI to one document, then rank its chunks by intent and optional vector similarity."""
    from .search import passage_intent_score

    normalized_doi = str(doi or "").strip().lower().rstrip(".,;:!?)]}")
    if not normalized_doi:
        return []

    top_k = max(1, min(int(top_k), 50))
    filter_sql, filter_params = _search_filters(filters)

    select_fields = """c.id, c.document_id, c.chunk_index, c.heading, c.content,
        c.approx_tokens,
        COALESCE(NULLIF(BTRIM(d.title), ''), d.canonical_url) AS title,
        d.canonical_url, d.original_url, d.author, d.published_at, d.doi,
        d.document_type, d.content_type, d.score_total, d.score_band,
        d.metadata->>'source_name' AS source_name,
        d.metadata->>'source_category' AS source_category,
        d.metadata->>'trust_tier' AS trust_tier,
        d.metadata->>'rights_review' AS rights_review,
        c.metadata->>'evidence_scope' AS evidence_scope,
        COALESCE(d.metadata->>'source_domain',
          split_part(split_part(d.canonical_url, '/', 3), ':', 1)) AS source_domain"""

    if query_embedding is not None:
        vector_settings = get_settings()
        vector_select = (
            ", CASE WHEN c.embedding IS NOT NULL "
            "AND c.metadata->>'embedding_model' = %s "
            "AND c.metadata->>'embedding_dimensions' = %s "
            "THEN (1 - (c.embedding <=> %s)) ELSE NULL END AS vector_score"
        )
        vector_params = [
            str(vector_settings.embedding_model),
            str(vector_settings.embedding_dimension),
            Vector(query_embedding),
        ]
    else:
        vector_select = ", NULL::double precision AS vector_score"
        vector_params = []

    with connect() as conn:
        document = conn.execute(
            """SELECT d.id
                 FROM documents d
                WHERE d.status = 'indexed'
                  AND COALESCE(d.content_type, '') <> 'duplicate_reference'
                  AND LOWER(REPLACE(REPLACE(REPLACE(TRIM(COALESCE(d.doi, '')),
                      'https://doi.org/', ''), 'http://doi.org/', ''),
                      'https://dx.doi.org/', '')) = %s
                  AND EXISTS (
                      SELECT 1 FROM chunks c WHERE c.document_id = d.id
                  )
                ORDER BY COALESCE(d.score_total, 0) DESC,
                         d.indexed_at DESC NULLS LAST
                LIMIT 1""",
            (normalized_doi,),
        ).fetchone()

        if not document:
            return []

        rows = conn.execute(
            f"""SELECT {select_fields}{vector_select}
                  FROM chunks c
                  JOIN documents d ON d.id = c.document_id
                 WHERE c.document_id = %s
                   AND d.status = 'indexed'
                   AND COALESCE(d.content_type, '') <> 'duplicate_reference'
                   {filter_sql}
                 ORDER BY c.chunk_index""",
            [*vector_params, document["id"], *filter_params],
        ).fetchall()

    ranked: list[dict[str, Any]] = []
    for raw in rows:
        item = dict(raw)
        score = passage_intent_score(
            query, item.get("heading"), item.get("content")
        )
        item["section_boost"] = score
        vector_score = item.get("vector_score")
        vector_score = float(vector_score) if vector_score is not None else None
        item["vector_score"] = vector_score
        item["match_mode"] = "doi_scoped_hybrid" if vector_score is not None else "doi_scoped"
        item["vector_rank"] = None
        item["text_rank"] = None
        ranked.append(item)

    vector_order = sorted(
        (item for item in ranked if item.get("vector_score") is not None),
        key=lambda item: float(item["vector_score"]),
        reverse=True,
    )
    for rank, item in enumerate(vector_order, start=1):
        item["vector_rank"] = rank

    intent_order = sorted(
        ranked,
        key=lambda item: (
            float(item["section_boost"]),
            -int(item.get("chunk_index") or 0),
        ),
        reverse=True,
    )
    for rank, item in enumerate(intent_order, start=1):
        item["text_rank"] = rank

    for item in ranked:
        vector_boost = (
            max(0.0, min(1.0, float(item["vector_score"]))) * 0.20
            if item.get("vector_score") is not None
            else 0.0
        )
        item["combined_score"] = round(0.60 + float(item["section_boost"]) + vector_boost, 6)

    ranked.sort(
        key=lambda item: (
            float(item["combined_score"]),
            float(item.get("vector_score") or 0.0),
            -int(item.get("chunk_index") or 0),
        ),
        reverse=True,
    )
    return ranked[:top_k]


def search_chunks_lexical(
    query: str,
    top_k: int = 8,
    filters: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Selective two-pass retrieval using the existing GIN full-text index.

    First pass requires the user's core terms. Only when it returns too few
    candidates do we run an AND of a few gold-market synonym groups. Avoiding
    a single broad OR query prevents ranking most of the corpus on every ask.
    """
    from .search import (
        grouped_tsquery,
        passage_relevance_boost,
        query_requests_single_document_detail,
    )

    if not query or not query.strip():
        return []

    top_k = max(1, min(int(top_k), 50))
    candidate_limit = min(max(top_k * 12, 96), 240)
    fallback_query = grouped_tsquery(query, max_groups=4)
    filter_sql, filter_params = _search_filters(filters)

    select_fields = """c.id, c.document_id, c.chunk_index, c.heading, c.content,
        c.approx_tokens,
        COALESCE(NULLIF(BTRIM(d.title), ''), d.canonical_url) AS title,
        d.canonical_url, d.original_url, d.author, d.published_at, d.doi,
        d.document_type, d.content_type, d.score_total, d.score_band,
        d.metadata->>'source_name' AS source_name,
        d.metadata->>'source_category' AS source_category,
        d.metadata->>'trust_tier' AS trust_tier,
        d.metadata->>'rights_review' AS rights_review,
        c.metadata->>'evidence_scope' AS evidence_scope,
        COALESCE(d.metadata->>'source_domain',
          split_part(split_part(d.canonical_url, '/', 3), ':', 1)) AS source_domain"""

    strict_rows: list[dict[str, Any]] = []
    fallback_rows: list[dict[str, Any]] = []

    with connect() as conn:
        conn.execute("SET LOCAL statement_timeout = '8000ms'")
        # This expression matches idx_chunks_fts. Prefer its GIN bitmap path
        # for the selective full-text predicate.
        conn.execute("SET LOCAL enable_seqscan = off")

        strict_rows = list(conn.execute(
            f"""SELECT {select_fields},
                       ts_rank_cd(
                         to_tsvector('english', c.search_text),
                         websearch_to_tsquery('english', %s), 32
                       ) AS text_score
                  FROM chunks c
                  JOIN documents d ON d.id = c.document_id
                 WHERE d.status = 'indexed'
                   AND COALESCE(d.content_type, '') <> 'duplicate_reference'
                   AND to_tsvector('english', c.search_text)
                       @@ websearch_to_tsquery('english', %s)
                   {filter_sql}
                 ORDER BY text_score DESC, d.score_total DESC NULLS LAST
                 LIMIT %s""",
            [query, query, *filter_params, candidate_limit],
        ).fetchall())

        # Exact lexical matches are preferred. Synonym expansion is only a
        # recovery path when the exact query finds nothing; running it for
        # merely "fewer than top_k" results needlessly scans broad postings.
        if fallback_query and not strict_rows:
            try:
                # A nested transaction creates a savepoint. If the bounded
                # fallback times out, roll back only this search pass and keep
                # the request alive with an empty/partial result.
                with conn.transaction():
                    conn.execute("SET LOCAL statement_timeout = '1200ms'")
                    fallback_rows = list(conn.execute(
                        f"""SELECT {select_fields},
                                   ts_rank_cd(
                                     to_tsvector('english', c.search_text),
                                     to_tsquery('english', %s), 32
                                   ) AS text_score
                              FROM chunks c
                              JOIN documents d ON d.id = c.document_id
                             WHERE d.status = 'indexed'
                               AND COALESCE(d.content_type, '') <> 'duplicate_reference'
                               AND to_tsvector('english', c.search_text)
                                   @@ to_tsquery('english', %s)
                               {filter_sql}
                             ORDER BY text_score DESC, d.score_total DESC NULLS LAST
                             LIMIT %s""",
                        [fallback_query, fallback_query, *filter_params, min(candidate_limit, 96)],
                    ).fetchall())
            except psycopg.errors.QueryCanceled:
                log.warning("Bounded synonym fallback timed out; returning strict retrieval results")

    strict_max = max(
        (float(row.get("text_score") or 0) for row in strict_rows),
        default=0.0,
    ) or 1.0
    fallback_max = max(
        (float(row.get("text_score") or 0) for row in fallback_rows),
        default=0.0,
    ) or 1.0
    ranked: dict[int, dict[str, Any]] = {}

    for rank, raw in enumerate(strict_rows, start=1):
        item = dict(raw)
        item["text_rank"] = rank
        item["vector_rank"] = None
        item["vector_score"] = None
        item["match_mode"] = "strict"
        item["section_boost"] = passage_relevance_boost(
            query, item.get("heading"), item.get("content")
        )
        item["combined_score"] = round(min(
            1.0,
            0.45 + 0.55 * min(1.0, float(item.get("text_score") or 0) / strict_max)
            + item["section_boost"],
        ), 6)
        ranked[int(item["id"])] = item

    for rank, raw in enumerate(fallback_rows, start=1):
        key = int(raw["id"])
        if key in ranked:
            continue
        item = dict(raw)
        item["text_rank"] = rank
        item["vector_rank"] = None
        item["vector_score"] = None
        item["match_mode"] = "synonym_expansion"
        item["section_boost"] = passage_relevance_boost(
            query, item.get("heading"), item.get("content")
        )
        item["combined_score"] = round(min(
            1.0,
            0.20 + 0.25 * min(1.0, float(item.get("text_score") or 0) / fallback_max)
            + item["section_boost"],
        ), 6)
        ranked[key] = item

    ordered = sorted(
        ranked.values(),
        key=lambda item: (
            item["combined_score"],
            float(item.get("score_total") or 0),
            str(item.get("published_at") or ""),
        ),
        reverse=True,
    )

    per_document: dict[str, int] = {}
    per_domain: dict[str, int] = {}
    output: list[dict[str, Any]] = []
    max_per_document = int(get_settings().rag_max_per_document)
    max_per_domain = int(get_settings().rag_max_per_domain)

    for item in ordered:
        document_id = str(item["document_id"])
        domain = (item.get("source_domain") or "unknown").lower()
        if per_document.get(document_id, 0) >= max_per_document:
            continue
        if per_domain.get(domain, 0) >= max_per_domain:
            continue
        per_document[document_id] = per_document.get(document_id, 0) + 1
        per_domain[domain] = per_domain.get(domain, 0) + 1
        output.append(item)
        if len(output) >= top_k:
            break

    return output
