"""Stage 7: Trade journal, proposal store, and performance evaluation.

Primary backend: PostgreSQL (matches Stage 1/2 architecture).
Fallback backend: SQLite (automatic when ``journal_backend='auto'`` and
PostgreSQL is unreachable, or explicit via ``journal_backend='sqlite'``),
ensuring durable trade journals, proposal approval state, and runtime state
work cleanly both in full Docker stacks and standalone demo runs.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import math
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import get_settings
from .types import (
    BrokerDeal,
    PerformanceMetrics,
    SetupType,
    TradeDirection,
    TradeProposal,
    TradeRecord,
    TradeStatus,
)

log = logging.getLogger(__name__)


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _safe_pf(gross_profit: float, gross_loss: float) -> float:
    if gross_loss > 0:
        return round(gross_profit / gross_loss, 4)
    return 999.99 if gross_profit > 0 else 0.0


def _ensure_aware(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def compute_metrics_from_records(
    records: list[TradeRecord],
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    initial_equity: float = 10000.0,
) -> PerformanceMetrics:
    """Compute aggregate performance metrics from TradeRecord items."""
    # Performance windows describe when a trade completed, not when its
    # proposal was created. Pending, rejected, failed and open rows must not
    # be counted as completed trades.
    closed = [
        r for r in records
        if r.status == TradeStatus.CLOSED and r.pnl_usd is not None
    ]
    if period_start:
        ps = _ensure_aware(period_start)
        closed = [
            r for r in closed
            if _ensure_aware(r.closed_at or r.created_at) >= ps
        ]
    if period_end:
        pe = _ensure_aware(period_end)
        closed = [
            r for r in closed
            if _ensure_aware(r.closed_at or r.created_at) <= pe
        ]
    closed.sort(key=lambda r: _ensure_aware(r.closed_at or r.created_at))
    winning = [r for r in closed if (r.pnl_usd or 0.0) > 0]
    losing = [r for r in closed if (r.pnl_usd or 0.0) < 0]
    breakeven = [r for r in closed if (r.pnl_usd or 0.0) == 0]

    total_pnl = sum(r.pnl_usd or 0.0 for r in closed)
    gross_profit = sum(r.pnl_usd or 0.0 for r in winning)
    gross_loss = abs(sum(r.pnl_usd or 0.0 for r in losing))
    win_rate = len(winning) / len(closed) if closed else 0.0
    profit_factor = _safe_pf(gross_profit, gross_loss)
    avg_win = gross_profit / len(winning) if winning else 0.0
    avg_loss = gross_loss / len(losing) if losing else 0.0
    avg_pnl = total_pnl / len(closed) if closed else 0.0

    # Peak-to-trough drawdown relative to initial equity + running PnL
    base_eq = max(float(initial_equity), 1.0)
    equity = base_eq
    peak = base_eq
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    for r in closed:
        equity += r.pnl_usd or 0.0
        peak = max(peak, equity)
        dd_usd = peak - equity
        dd_pct = (dd_usd / peak * 100.0) if peak > 0 else 0.0
        if dd_usd > max_dd_usd:
            max_dd_usd = dd_usd
        if dd_pct > max_dd_pct:
            max_dd_pct = dd_pct

    expectancy = (win_rate * avg_win) - ((1.0 - win_rate) * avg_loss) if closed else 0.0

    max_cons_win = max_cons_loss = 0
    cur_win = cur_loss = 0
    by_direction: dict[str, int] = {}
    by_condition: dict[str, int] = {}
    rr_values: list[float] = []

    for r in closed:
        pnl = r.pnl_usd or 0.0
        if pnl > 0:
            cur_win += 1
            cur_loss = 0
            max_cons_win = max(max_cons_win, cur_win)
        elif pnl < 0:
            cur_loss += 1
            cur_win = 0
            max_cons_loss = max(max_cons_loss, cur_loss)
        else:
            cur_win = cur_loss = 0

        dir_key = r.direction.value if isinstance(r.direction, TradeDirection) else str(r.direction)
        by_direction[dir_key] = by_direction.get(dir_key, 0) + 1

        meta = r.metadata or {}
        cond_key = str(meta.get("market_condition") or meta.get("setup_type") or "unknown")
        by_condition[cond_key] = by_condition.get(cond_key, 0) + 1

        if r.entry_price and r.stop_loss and r.take_profit:
            risk = abs(r.entry_price - r.stop_loss)
            reward = abs(r.take_profit - r.entry_price)
            if risk > 0:
                rr_values.append(reward / risk)

    avg_rr = sum(rr_values) / len(rr_values) if rr_values else 0.0

    # Sharpe uses daily realized portfolio returns, not raw per-trade USD P/L.
    daily_pnl: dict[str, float] = {}
    for record in closed:
        closed_at = _ensure_aware(record.closed_at or record.created_at)
        day_key = closed_at.date().isoformat()
        daily_pnl[day_key] = daily_pnl.get(day_key, 0.0) + float(record.pnl_usd or 0.0)

    daily_returns: list[float] = []
    daily_equity = base_eq
    for day_key in sorted(daily_pnl):
        if daily_equity <= 0:
            daily_returns = []
            break
        daily_returns.append(daily_pnl[day_key] / daily_equity)
        daily_equity += daily_pnl[day_key]
    if len(daily_returns) >= 2:
        mean_return = sum(daily_returns) / len(daily_returns)
        variance = sum((value - mean_return) ** 2 for value in daily_returns) / len(daily_returns)
        std_return = math.sqrt(variance)
        sharpe = mean_return / std_return * math.sqrt(252.0) if std_return > 0 else None
    else:
        sharpe = None

    return PerformanceMetrics(
        period_start=period_start,
        period_end=period_end,
        total_trades=len(closed),
        winning_trades=len(winning),
        losing_trades=len(losing),
        breakeven_trades=len(breakeven),
        win_rate=round(win_rate, 4),
        total_pnl_usd=round(total_pnl, 2),
        gross_profit_usd=round(gross_profit, 2),
        gross_loss_usd=round(gross_loss, 2),
        profit_factor=profit_factor,
        average_win_usd=round(avg_win, 2),
        average_loss_usd=round(avg_loss, 2),
        average_pnl_usd=round(avg_pnl, 2),
        max_drawdown_usd=round(max_dd_usd, 2),
        max_drawdown_pct=round(max_dd_pct, 2),
        expectancy_usd=round(expectancy, 2),
        average_rr_ratio=round(avg_rr, 4),
        sharpe_ratio=round(sharpe, 4) if sharpe is not None else None,
        max_consecutive_losses=max_cons_loss,
        max_consecutive_wins=max_cons_win,
        trades_by_direction=by_direction,
        trades_by_condition=by_condition,
        metadata={
            "closed_trades": len(closed),
            "initial_equity": base_eq,
            "final_equity": round(equity, 2),
            "sharpe_method": "annualized daily realized portfolio returns; undefined with fewer than two trading days",
            "computed_at": datetime.now(timezone.utc).isoformat(),
        },
    )


class TradeJournal:
    """Durable trade journal, proposal queue, and runtime state store."""

    def __init__(self, backend: str | None = None, sqlite_path: Path | str | None = None):
        settings = get_settings()
        requested = (backend or getattr(settings, "journal_backend", "auto")).lower()
        self.sqlite_path = Path(sqlite_path or getattr(settings, "journal_sqlite_path", Path("./data/trading_journal.db")))
        self.backend = self._select_backend(requested)
        self._ensure_schema()

    def _probe_auto_backend(self) -> str:
        """Choose once; an unavailable PostgreSQL server must not trigger runtime switching."""
        try:
            from .strategy import _pg_quick_check
            if not _pg_quick_check(timeout=0.5):
                return "sqlite"
            import psycopg
            settings = get_settings()
            with psycopg.connect(settings.database_url, connect_timeout=1) as conn:
                conn.execute("SELECT 1")
            return "postgres"
        except Exception as exc:
            log.info("PostgreSQL unavailable during first backend selection (%s); pinning SQLite", exc)
            return "sqlite"

    def _select_backend(self, requested: str) -> str:
        requested = str(requested or "auto").strip().lower()
        if requested in {"sqlite", "postgres"}:
            return requested
        if requested != "auto":
            raise ValueError("JOURNAL_BACKEND must be one of: auto, postgres, sqlite")

        # The first auto-selection is persisted beside the SQLite journal. Every
        # process on this host reads the same choice even if PostgreSQL later
        # recovers or becomes unavailable. A pinned PostgreSQL outage now fails
        # closed instead of silently creating a second journal in SQLite.
        marker = self.sqlite_path.with_name(self.sqlite_path.name + ".backend")
        marker.parent.mkdir(parents=True, exist_ok=True)
        with marker.open("a+", encoding="ascii") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            handle.seek(0)
            selected = handle.read().strip().lower()
            if not selected:
                selected = self._probe_auto_backend()
                if selected not in {"sqlite", "postgres"}:
                    raise RuntimeError("Automatic journal selection returned an invalid backend.")
                handle.seek(0)
                handle.truncate()
                handle.write(selected + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            elif selected not in {"sqlite", "postgres"}:
                raise RuntimeError(
                    f"Journal backend marker {marker} is invalid; repair it explicitly before trading."
                )
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return selected

    def _pg_connect(self):
        from ..db import connect
        return connect()

    def _sqlite_connect(self) -> sqlite3.Connection:
        self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.sqlite_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema(self) -> None:
        if self.backend == "postgres":
            statements = [
                """CREATE TABLE IF NOT EXISTS trade_journal (
                    trade_id TEXT PRIMARY KEY,
                    proposal_id TEXT,
                    signal_id TEXT,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    entry_price DOUBLE PRECISION,
                    stop_loss DOUBLE PRECISION,
                    take_profit DOUBLE PRECISION,
                    position_size_lots DOUBLE PRECISION NOT NULL,
                    risk_amount_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending_approval',
                    broker_order_id TEXT,
                    broker_position_ticket TEXT,
                    open_order_id TEXT,
                    close_price DOUBLE PRECISION,
                    pnl_usd DOUBLE PRECISION,
                    pnl_pips DOUBLE PRECISION,
                    duration_minutes INTEGER,
                    exit_reason TEXT,
                    rejection_reason TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    submitted_at TIMESTAMPTZ,
                    filled_at TIMESTAMPTZ,
                    closed_at TIMESTAMPTZ,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
                )""",
                "CREATE INDEX IF NOT EXISTS idx_trade_journal_symbol ON trade_journal(symbol)",
                "CREATE INDEX IF NOT EXISTS idx_trade_journal_status ON trade_journal(status)",
                "CREATE INDEX IF NOT EXISTS idx_trade_journal_created ON trade_journal(created_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_trade_journal_proposal ON trade_journal(proposal_id)",
                "ALTER TABLE trade_journal ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
                """CREATE TABLE IF NOT EXISTS trade_proposals (
                    proposal_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    setup_type TEXT NOT NULL DEFAULT 'setup',
                    timeframe TEXT NOT NULL DEFAULT 'M15',
                    status TEXT NOT NULL,
                    payload JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""",
                """CREATE TABLE IF NOT EXISTS performance_snapshots (
                    id BIGSERIAL PRIMARY KEY,
                    period_start TIMESTAMPTZ,
                    period_end TIMESTAMPTZ,
                    metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""",
                """CREATE TABLE IF NOT EXISTS trading_runtime_state (
                    key TEXT PRIMARY KEY,
                    value JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""",
                """CREATE TABLE IF NOT EXISTS trade_execution_claims (
                    proposal_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    detail JSONB NOT NULL DEFAULT '{}'::jsonb
                )""",
                """CREATE TABLE IF NOT EXISTS trade_active_symbol_claims (
                    symbol TEXT NOT NULL,
                    proposal_id TEXT NOT NULL UNIQUE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (symbol, proposal_id)
                )""",
                "ALTER TABLE trade_active_symbol_claims DROP CONSTRAINT IF EXISTS trade_active_symbol_claims_pkey",
                "ALTER TABLE trade_active_symbol_claims ADD CONSTRAINT trade_active_symbol_claims_pkey PRIMARY KEY (symbol, proposal_id)",
                """CREATE TABLE IF NOT EXISTS mt5_deals (
                    deal_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    position_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    deal_type TEXT NOT NULL,
                    entry TEXT NOT NULL,
                    volume DOUBLE PRECISION NOT NULL,
                    price DOUBLE PRECISION NOT NULL,
                    profit DOUBLE PRECISION NOT NULL DEFAULT 0,
                    swap DOUBLE PRECISION NOT NULL DEFAULT 0,
                    commission DOUBLE PRECISION NOT NULL DEFAULT 0,
                    fee DOUBLE PRECISION NOT NULL DEFAULT 0,
                    deal_time TIMESTAMPTZ NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    comment TEXT NOT NULL DEFAULT '',
                    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""",
                "ALTER TABLE mt5_deals ADD COLUMN IF NOT EXISTS fee DOUBLE PRECISION NOT NULL DEFAULT 0",
                "CREATE INDEX IF NOT EXISTS idx_mt5_deals_position ON mt5_deals(position_id)",
                "CREATE INDEX IF NOT EXISTS idx_mt5_deals_symbol_time ON mt5_deals(symbol, deal_time)",
            ]
            with self._pg_connect() as conn:
                with conn.cursor() as cur:
                    for stmt in statements:
                        cur.execute(stmt)
        else:
            with self._sqlite_connect() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS trade_journal (
                        trade_id TEXT PRIMARY KEY,
                        proposal_id TEXT,
                        signal_id TEXT,
                        symbol TEXT NOT NULL,
                        direction TEXT NOT NULL,
                        entry_price REAL,
                        stop_loss REAL,
                        take_profit REAL,
                        position_size_lots REAL NOT NULL,
                        risk_amount_usd REAL NOT NULL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'pending_approval',
                        broker_order_id TEXT,
                        broker_position_ticket TEXT,
                        open_order_id TEXT,
                        close_price REAL,
                        pnl_usd REAL,
                        pnl_pips REAL,
                        duration_minutes INTEGER,
                        exit_reason TEXT,
                        rejection_reason TEXT,
                        created_at TEXT NOT NULL,
                        submitted_at TEXT,
                        filled_at TEXT,
                        closed_at TEXT,
                        updated_at TEXT NOT NULL,
                        metadata TEXT NOT NULL DEFAULT '{}'
                    );
                    CREATE INDEX IF NOT EXISTS idx_trade_journal_status ON trade_journal(status);
                    CREATE INDEX IF NOT EXISTS idx_trade_journal_created ON trade_journal(created_at);
                    CREATE TABLE IF NOT EXISTS trade_proposals (
                        proposal_id TEXT PRIMARY KEY,
                        symbol TEXT NOT NULL,
                        direction TEXT NOT NULL,
                        setup_type TEXT NOT NULL DEFAULT 'setup',
                        timeframe TEXT NOT NULL DEFAULT 'M15',
                        status TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS performance_snapshots (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        period_start TEXT,
                        period_end TEXT,
                        metrics TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS trading_runtime_state (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS trade_execution_claims (
                        proposal_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        detail TEXT NOT NULL DEFAULT '{}'
                    );
                    CREATE TABLE IF NOT EXISTS trade_active_symbol_claims (
                        symbol TEXT NOT NULL,
                        proposal_id TEXT NOT NULL UNIQUE,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (symbol, proposal_id)
                    );
                    CREATE TABLE IF NOT EXISTS mt5_deals (
                        deal_id TEXT PRIMARY KEY,
                        order_id TEXT NOT NULL,
                        position_id TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        deal_type TEXT NOT NULL,
                        entry TEXT NOT NULL,
                        volume REAL NOT NULL,
                        price REAL NOT NULL,
                        profit REAL NOT NULL DEFAULT 0,
                        swap REAL NOT NULL DEFAULT 0,
                        commission REAL NOT NULL DEFAULT 0,
                        fee REAL NOT NULL DEFAULT 0,
                        deal_time TEXT NOT NULL,
                        reason TEXT NOT NULL DEFAULT '',
                        comment TEXT NOT NULL DEFAULT '',
                        synced_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_mt5_deals_position ON mt5_deals(position_id);
                    CREATE INDEX IF NOT EXISTS idx_mt5_deals_symbol_time ON mt5_deals(symbol, deal_time);
                    """
                )
                deal_columns = {
                    row["name"] for row in conn.execute("PRAGMA table_info(mt5_deals)").fetchall()
                }
                if "fee" not in deal_columns:
                    conn.execute(
                        "ALTER TABLE mt5_deals ADD COLUMN fee REAL NOT NULL DEFAULT 0"
                    )

                # Migrate the legacy one-claim-per-symbol table to one active
                # reservation per proposal, allowing several independent
                # XAUUSD positions while retaining atomic capacity accounting.
                claim_columns = conn.execute(
                    "PRAGMA table_info(trade_active_symbol_claims)"
                ).fetchall()
                claim_pk = [
                    row["name"]
                    for row in sorted(claim_columns, key=lambda item: int(item["pk"]))
                    if int(row["pk"]) > 0
                ]
                if claim_pk != ["symbol", "proposal_id"]:
                    conn.execute(
                        "ALTER TABLE trade_active_symbol_claims "
                        "RENAME TO trade_active_symbol_claims_legacy"
                    )
                    conn.execute(
                        """CREATE TABLE trade_active_symbol_claims (
                            symbol TEXT NOT NULL,
                            proposal_id TEXT NOT NULL UNIQUE,
                            created_at TEXT NOT NULL,
                            PRIMARY KEY (symbol, proposal_id)
                        )"""
                    )
                    conn.execute(
                        """INSERT OR IGNORE INTO trade_active_symbol_claims
                           (symbol, proposal_id, created_at)
                           SELECT symbol, proposal_id, created_at
                           FROM trade_active_symbol_claims_legacy"""
                    )
                    conn.execute("DROP TABLE trade_active_symbol_claims_legacy")

    # ------------------------------------------------------------------
    # Trade journal CRUD
    # ------------------------------------------------------------------
    async def write(self, record: TradeRecord) -> None:
        now = datetime.now(timezone.utc)
        created = _ensure_aware(record.created_at) if record.created_at else now
        direction = record.direction.value if isinstance(record.direction, TradeDirection) else str(record.direction)
        status = record.status.value if isinstance(record.status, TradeStatus) else str(record.status)
        meta_json = json.dumps(record.metadata or {}, default=str)

        if self.backend == "postgres":
            with self._pg_connect() as conn:
                conn.execute(
                    """INSERT INTO trade_journal(
                        trade_id, proposal_id, signal_id, symbol, direction,
                        entry_price, stop_loss, take_profit, position_size_lots,
                        risk_amount_usd, status, broker_order_id, broker_position_ticket,
                        open_order_id, close_price, pnl_usd, pnl_pips,
                        duration_minutes, exit_reason, rejection_reason,
                        created_at, submitted_at, filled_at, closed_at, metadata
                    ) VALUES (
                        %(trade_id)s,%(proposal_id)s,%(signal_id)s,%(symbol)s,%(direction)s,
                        %(entry_price)s,%(stop_loss)s,%(take_profit)s,%(position_size_lots)s,
                        %(risk_amount_usd)s,%(status)s,%(broker_order_id)s,%(broker_position_ticket)s,
                        %(open_order_id)s,%(close_price)s,%(pnl_usd)s,%(pnl_pips)s,
                        %(duration_minutes)s,%(exit_reason)s,%(rejection_reason)s,
                        %(created_at)s,%(submitted_at)s,%(filled_at)s,%(closed_at)s,%(metadata)s::jsonb
                    ) ON CONFLICT(trade_id) DO UPDATE SET
                        status=EXCLUDED.status,
                        entry_price=COALESCE(EXCLUDED.entry_price, trade_journal.entry_price),
                        position_size_lots=EXCLUDED.position_size_lots,
                        broker_order_id=COALESCE(EXCLUDED.broker_order_id, trade_journal.broker_order_id),
                        broker_position_ticket=COALESCE(EXCLUDED.broker_position_ticket, trade_journal.broker_position_ticket),
                        open_order_id=COALESCE(EXCLUDED.open_order_id, trade_journal.open_order_id),
                        stop_loss=COALESCE(EXCLUDED.stop_loss, trade_journal.stop_loss),
                        take_profit=COALESCE(EXCLUDED.take_profit, trade_journal.take_profit),
                        close_price=EXCLUDED.close_price,
                        pnl_usd=EXCLUDED.pnl_usd,
                        pnl_pips=EXCLUDED.pnl_pips,
                        duration_minutes=EXCLUDED.duration_minutes,
                        exit_reason=EXCLUDED.exit_reason,
                        rejection_reason=EXCLUDED.rejection_reason,
                        submitted_at=EXCLUDED.submitted_at,
                        filled_at=EXCLUDED.filled_at,
                        closed_at=EXCLUDED.closed_at,
                        metadata=trade_journal.metadata || EXCLUDED.metadata,
                        updated_at=NOW()""",
                    {
                        "trade_id": record.trade_id,
                        "proposal_id": record.proposal_id,
                        "signal_id": record.signal_id,
                        "symbol": record.symbol,
                        "direction": direction,
                        "entry_price": record.entry_price,
                        "stop_loss": record.stop_loss,
                        "take_profit": record.take_profit,
                        "position_size_lots": record.position_size_lots,
                        "risk_amount_usd": record.risk_amount_usd,
                        "status": status,
                        "broker_order_id": record.broker_order_id,
                        "broker_position_ticket": record.broker_position_ticket,
                        "open_order_id": record.open_order_id,
                        "close_price": record.close_price,
                        "pnl_usd": record.pnl_usd,
                        "pnl_pips": record.pnl_pips,
                        "duration_minutes": record.duration_minutes,
                        "exit_reason": record.exit_reason,
                        "rejection_reason": record.rejection_reason,
                        "created_at": created,
                        "submitted_at": record.submitted_at,
                        "filled_at": record.filled_at,
                        "closed_at": record.closed_at,
                        "metadata": meta_json,
                    },
                )
        else:
            with self._sqlite_connect() as conn:
                existing = conn.execute(
                    "SELECT metadata FROM trade_journal WHERE trade_id=?", (record.trade_id,)
                ).fetchone()
                merged_meta = dict(record.metadata or {})
                if existing and existing["metadata"]:
                    try:
                        prev = json.loads(existing["metadata"])
                        prev.update(merged_meta)
                        merged_meta = prev
                    except Exception:
                        pass
                conn.execute(
                    """INSERT INTO trade_journal(
                        trade_id, proposal_id, signal_id, symbol, direction,
                        entry_price, stop_loss, take_profit, position_size_lots,
                        risk_amount_usd, status, broker_order_id, broker_position_ticket,
                        open_order_id, close_price, pnl_usd, pnl_pips,
                        duration_minutes, exit_reason, rejection_reason,
                        created_at, submitted_at, filled_at, closed_at, updated_at, metadata
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(trade_id) DO UPDATE SET
                        status=excluded.status,
                        entry_price=COALESCE(excluded.entry_price, trade_journal.entry_price),
                        position_size_lots=excluded.position_size_lots,
                        broker_order_id=COALESCE(excluded.broker_order_id, trade_journal.broker_order_id),
                        broker_position_ticket=COALESCE(excluded.broker_position_ticket, trade_journal.broker_position_ticket),
                        open_order_id=COALESCE(excluded.open_order_id, trade_journal.open_order_id),
                        stop_loss=COALESCE(excluded.stop_loss, trade_journal.stop_loss),
                        take_profit=COALESCE(excluded.take_profit, trade_journal.take_profit),
                        close_price=excluded.close_price,
                        pnl_usd=excluded.pnl_usd,
                        pnl_pips=excluded.pnl_pips,
                        duration_minutes=excluded.duration_minutes,
                        exit_reason=excluded.exit_reason,
                        rejection_reason=excluded.rejection_reason,
                        submitted_at=excluded.submitted_at,
                        filled_at=excluded.filled_at,
                        closed_at=excluded.closed_at,
                        updated_at=excluded.updated_at,
                        metadata=excluded.metadata""",
                    (
                        record.trade_id, record.proposal_id, record.signal_id, record.symbol, direction,
                        record.entry_price, record.stop_loss, record.take_profit, record.position_size_lots,
                        record.risk_amount_usd, status, record.broker_order_id, record.broker_position_ticket,
                        record.open_order_id, record.close_price, record.pnl_usd, record.pnl_pips,
                        record.duration_minutes, record.exit_reason, record.rejection_reason,
                        _iso(created), _iso(record.submitted_at), _iso(record.filled_at), _iso(record.closed_at),
                        _iso(now), json.dumps(merged_meta, default=str),
                    ),
                )

        # Any broker-confirmed CLOSED journal write releases its active symbol
        # reservation. Partial closes remain OPEN and keep their reservation.
        if status == TradeStatus.CLOSED.value and record.proposal_id:
            self.release_execution_symbol(record.proposal_id)

    async def update(self, record: TradeRecord) -> None:
        await self.write(record)

    async def get_by_id(self, trade_id: str) -> TradeRecord | None:
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                row = conn.execute("SELECT * FROM trade_journal WHERE trade_id=%s", (trade_id,)).fetchone()
        else:
            with self._sqlite_connect() as conn:
                row = conn.execute("SELECT * FROM trade_journal WHERE trade_id=?", (trade_id,)).fetchone()
        return self._row_to_record(dict(row)) if row else None

    async def get_open_trades(self) -> list[TradeRecord]:
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM trade_journal WHERE status IN ('open','filled','submitted') ORDER BY created_at DESC"
                ).fetchall()
        else:
            with self._sqlite_connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM trade_journal WHERE status IN ('open','filled','submitted') ORDER BY created_at DESC"
                ).fetchall()
        return [self._row_to_record(dict(r)) for r in rows]

    async def find_by_position(self, position_ticket: str) -> TradeRecord | None:
        """Find an active journal row by MT5 ticket, order ID, or stable identifier."""
        target = str(position_ticket)
        # MT5 POSITION_IDENTIFIER can differ from POSITION_TICKET. The
        # synchronizer stores it in metadata so management can still match
        # the active broker position after ticket changes.
        records = await self.get_open_trades()
        for record in records:
            meta = record.metadata or {}
            candidates = {
                str(value)
                for value in (
                    record.broker_position_ticket,
                    record.broker_order_id,
                    record.open_order_id,
                    meta.get("mt5_position_id"),
                )
                if value not in (None, "")
            }
            if target in candidates:
                return record
        return None

    async def get_all(self, limit: int = 1000) -> list[TradeRecord]:
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM trade_journal ORDER BY created_at DESC LIMIT %s", (limit,)
                ).fetchall()
        else:
            with self._sqlite_connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM trade_journal ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [self._row_to_record(dict(r)) for r in rows]

    async def get_daily_loss_usd(self, day_utc: datetime | None = None) -> float:
        """Return realized daily loss from broker history on MT5 demo accounts."""
        ref = (day_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        start = ref.replace(hour=0, minute=0, second=0, microsecond=0)

        if get_settings().broker_type == "mt5_demo":
            # Avoid counting incomplete/duplicated local trade rows. Rebuild
            # today's realized result from unique broker position histories.
            from .mt5_sync import CLOSING_ENTRIES, _aware, _deal_pnl, _group_deals

            state = self.get_state("mt5_sync_status", {}) or {}
            active_ids = {
                str(value)
                for value in state.get("open_position_ids", [])
            } if isinstance(state, dict) else set()
            groups = _group_deals(self.get_mt5_deals(symbol="XAUUSD"))
            net = 0.0
            for position_id, deals in groups.items():
                closing = [deal for deal in deals if deal.entry in CLOSING_ENTRIES]
                if not closing or position_id in active_ids:
                    continue
                close_time = max(
                    (_aware(deal.time) for deal in closing if _aware(deal.time) is not None),
                    default=None,
                )
                if close_time is not None and close_time >= start:
                    net += sum(_deal_pnl(deal) for deal in deals)
            return round(abs(net), 2) if net < 0 else 0.0

        records = await self.get_all(limit=1000)
        net = 0.0
        for r in records:
            if r.status == TradeStatus.CLOSED and r.pnl_usd is not None:
                ts = _ensure_aware(r.closed_at or r.created_at)
                if ts >= start:
                    net += r.pnl_usd
        return round(abs(net), 2) if net < 0 else 0.0


    # ------------------------------------------------------------------
    # Idempotent MT5 account-history store
    # ------------------------------------------------------------------
    def upsert_mt5_deals(self, deals: list[BrokerDeal]) -> int:
        """Persist broker history by MT5 deal ticket; repeated syncs are safe."""
        if not deals:
            return 0
        now = datetime.now(timezone.utc)
        rows = []
        for deal in deals:
            if deal.time is None:
                log.warning("Skipping MT5 deal %s without a timestamp", deal.ticket)
                continue
            rows.append({
                "deal_id": str(deal.ticket),
                "order_id": str(deal.order),
                "position_id": str(deal.position_id),
                "symbol": str(deal.symbol),
                "deal_type": str(deal.type).lower(),
                "entry": str(deal.entry).lower(),
                "volume": float(deal.volume),
                "price": float(deal.price),
                "profit": float(deal.profit),
                "swap": float(deal.swap),
                "commission": float(deal.commission),
                "fee": float(deal.fee),
                "deal_time": _ensure_aware(deal.time),
                "reason": str(deal.reason or ""),
                "comment": str(deal.comment or ""),
                "synced_at": now,
            })
        if not rows:
            return 0

        if self.backend == "postgres":
            with self._pg_connect() as conn:
                for row in rows:
                    conn.execute(
                        """INSERT INTO mt5_deals(
                            deal_id, order_id, position_id, symbol, deal_type, entry,
                            volume, price, profit, swap, commission, fee, deal_time,
                            reason, comment, synced_at
                        ) VALUES (
                            %(deal_id)s, %(order_id)s, %(position_id)s, %(symbol)s,
                            %(deal_type)s, %(entry)s, %(volume)s, %(price)s,
                            %(profit)s, %(swap)s, %(commission)s, %(fee)s, %(deal_time)s,
                            %(reason)s, %(comment)s, %(synced_at)s
                        )
                        ON CONFLICT(deal_id) DO UPDATE SET
                            order_id=EXCLUDED.order_id,
                            position_id=EXCLUDED.position_id,
                            symbol=EXCLUDED.symbol,
                            deal_type=EXCLUDED.deal_type,
                            entry=EXCLUDED.entry,
                            volume=EXCLUDED.volume,
                            price=EXCLUDED.price,
                            profit=EXCLUDED.profit,
                            swap=EXCLUDED.swap,
                            commission=EXCLUDED.commission,
                            fee=EXCLUDED.fee,
                            deal_time=EXCLUDED.deal_time,
                            reason=EXCLUDED.reason,
                            comment=EXCLUDED.comment,
                            synced_at=NOW()""",
                        row,
                    )
        else:
            with self._sqlite_connect() as conn:
                conn.executemany(
                    """INSERT INTO mt5_deals(
                        deal_id, order_id, position_id, symbol, deal_type, entry,
                        volume, price, profit, swap, commission, fee, deal_time,
                        reason, comment, synced_at
                    ) VALUES (
                        :deal_id, :order_id, :position_id, :symbol, :deal_type,
                        :entry, :volume, :price, :profit, :swap, :commission, :fee,
                        :deal_time, :reason, :comment, :synced_at
                    )
                    ON CONFLICT(deal_id) DO UPDATE SET
                        order_id=excluded.order_id,
                        position_id=excluded.position_id,
                        symbol=excluded.symbol,
                        deal_type=excluded.deal_type,
                        entry=excluded.entry,
                        volume=excluded.volume,
                        price=excluded.price,
                        profit=excluded.profit,
                        swap=excluded.swap,
                        commission=excluded.commission,
                        fee=excluded.fee,
                        deal_time=excluded.deal_time,
                        reason=excluded.reason,
                        comment=excluded.comment,
                        synced_at=excluded.synced_at""",
                    [
                        {
                            **row,
                            "deal_time": _iso(row["deal_time"]),
                            "synced_at": _iso(row["synced_at"]),
                        }
                        for row in rows
                    ]
                )
        log.info("Upserted %d MT5 deal-history rows (unique by deal ticket)", len(rows))
        return len(rows)

    def get_mt5_deals(
        self,
        symbol: str = "XAUUSD",
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        position_id: str | int | None = None,
        limit: int = 250000,
    ) -> list[BrokerDeal]:
        """Read persisted MT5 deals in broker-time order."""
        clauses: list[str] = []
        params: list[Any] = []
        if symbol:
            clauses.append("symbol = %s" if self.backend == "postgres" else "symbol = ?")
            params.append(symbol)
        if start_time is not None:
            clauses.append("deal_time >= %s" if self.backend == "postgres" else "deal_time >= ?")
            params.append(_ensure_aware(start_time) if self.backend == "postgres" else _iso(_ensure_aware(start_time)))
        if end_time is not None:
            clauses.append("deal_time <= %s" if self.backend == "postgres" else "deal_time <= ?")
            params.append(_ensure_aware(end_time) if self.backend == "postgres" else _iso(_ensure_aware(end_time)))
        if position_id is not None:
            clauses.append("position_id = %s" if self.backend == "postgres" else "position_id = ?")
            params.append(str(position_id))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        limit = max(1, min(int(limit), 500000))
        query = f"SELECT * FROM mt5_deals{where} ORDER BY deal_time ASC, deal_id ASC LIMIT {limit}"
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                rows = conn.execute(query, tuple(params)).fetchall()
        else:
            with self._sqlite_connect() as conn:
                rows = conn.execute(query, tuple(params)).fetchall()
        out: list[BrokerDeal] = []
        for raw in rows:
            row = dict(raw)
            out.append(BrokerDeal(
                ticket=str(row["deal_id"]),
                order=str(row["order_id"]),
                position_id=str(row["position_id"]),
                symbol=str(row["symbol"]),
                type=str(row["deal_type"]),
                entry=str(row["entry"]),
                volume=float(row["volume"]),
                price=float(row["price"]),
                profit=float(row["profit"]),
                swap=float(row["swap"]),
                commission=float(row["commission"]),
                time=_parse_dt(row["deal_time"]),
                reason=str(row.get("reason") or ""),
                comment=str(row.get("comment") or ""),
                fee=float(row.get("fee") or 0.0),
            ))
        return out

    # ------------------------------------------------------------------
    # Persistent proposal store (shared between CLI & Dashboard)
    # ------------------------------------------------------------------
    def claim_execution(
        self,
        proposal_id: str,
        symbol: str = "XAUUSD",
        *,
        max_simultaneous_positions: int = 2,
        max_positions_per_symbol: int = 2,
    ) -> bool:
        """Atomically reserve a unique proposal and one of the configured live position slots.

        The active-symbol table now holds one row per proposal. The transaction
        serializes capacity checks so distinct proposals cannot all pass against
        the same previously observed broker snapshot.
        """
        now = datetime.now(timezone.utc)
        proposal_id = str(proposal_id)
        symbol = str(symbol).strip().upper().replace("/", "")
        # A zero limit means unlimited concurrent reservations. The transaction
        # still serializes claims and enforces proposal_id uniqueness.
        max_total = max(0, int(max_simultaneous_positions))
        max_for_symbol = max(0, int(max_positions_per_symbol))

        if self.backend == "postgres":
            with self._pg_connect() as conn:
                # BULLIONYX is XAUUSD-only. A single transaction-scoped advisory
                # lock serializes all capacity reservations from this app.
                conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                    ("bullionyx:execution-capacity",),
                )
                inserted = conn.execute(
                    """INSERT INTO trade_execution_claims
                       (proposal_id,status,created_at,updated_at,detail)
                       VALUES (%s,'reserved',%s,%s,'{}'::jsonb)
                       ON CONFLICT(proposal_id) DO NOTHING
                       RETURNING proposal_id""",
                    (proposal_id, now, now),
                ).fetchone()
                if inserted is None:
                    return False

                counts = conn.execute(
                    """SELECT
                         COUNT(*) AS total_count,
                         COUNT(*) FILTER (WHERE symbol=%s) AS symbol_count
                       FROM trade_active_symbol_claims""",
                    (symbol,),
                ).fetchone()
                total_count = int(counts["total_count"])
                symbol_count = int(counts["symbol_count"])
                if (
                    (max_total > 0 and total_count >= max_total)
                    or (max_for_symbol > 0 and symbol_count >= max_for_symbol)
                ):
                    conn.execute(
                        "DELETE FROM trade_execution_claims WHERE proposal_id=%s",
                        (proposal_id,),
                    )
                    return False

                active = conn.execute(
                    """INSERT INTO trade_active_symbol_claims
                       (symbol,proposal_id,created_at)
                       VALUES (%s,%s,%s)
                       ON CONFLICT DO NOTHING
                       RETURNING proposal_id""",
                    (symbol, proposal_id, now),
                ).fetchone()
                if active is None:
                    conn.execute(
                        "DELETE FROM trade_execution_claims WHERE proposal_id=%s",
                        (proposal_id,),
                    )
                    return False
                return True

        with self._sqlite_connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """INSERT OR IGNORE INTO trade_execution_claims
                   (proposal_id,status,created_at,updated_at,detail)
                   VALUES (?,'reserved',?,?, '{}')""",
                (proposal_id, _iso(now), _iso(now)),
            )
            if cursor.rowcount != 1:
                return False

            counts = conn.execute(
                """SELECT
                     COUNT(*) AS total_count,
                     COALESCE(SUM(CASE WHEN symbol=? THEN 1 ELSE 0 END),0) AS symbol_count
                   FROM trade_active_symbol_claims""",
                (symbol,),
            ).fetchone()
            total_count = int(counts["total_count"])
            symbol_count = int(counts["symbol_count"])
            if (
                (max_total > 0 and total_count >= max_total)
                or (max_for_symbol > 0 and symbol_count >= max_for_symbol)
            ):
                conn.execute(
                    "DELETE FROM trade_execution_claims WHERE proposal_id=?",
                    (proposal_id,),
                )
                return False

            active = conn.execute(
                """INSERT OR IGNORE INTO trade_active_symbol_claims
                   (symbol,proposal_id,created_at) VALUES (?,?,?)""",
                (symbol, proposal_id, _iso(now)),
            )
            if active.rowcount != 1:
                conn.execute(
                    "DELETE FROM trade_execution_claims WHERE proposal_id=?",
                    (proposal_id,),
                )
                return False
            return True

    def list_active_symbol_claims(self) -> list[dict[str, Any]]:
        """Return unresolved symbol reservations for broker-history reconciliation."""
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                rows = conn.execute(
                    "SELECT symbol,proposal_id,created_at FROM trade_active_symbol_claims ORDER BY created_at"
                ).fetchall()
                return [dict(row) for row in rows]
        with self._sqlite_connect() as conn:
            rows = conn.execute(
                "SELECT symbol,proposal_id,created_at FROM trade_active_symbol_claims ORDER BY created_at"
            ).fetchall()
            return [dict(row) for row in rows]

    def release_execution_symbol(self, proposal_id: str) -> None:
        """Release the symbol slot only after the related trade is confirmed CLOSED."""
        if not proposal_id:
            return
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                conn.execute(
                    "DELETE FROM trade_active_symbol_claims WHERE proposal_id=%s",
                    (str(proposal_id),),
                )
        else:
            with self._sqlite_connect() as conn:
                conn.execute(
                    "DELETE FROM trade_active_symbol_claims WHERE proposal_id=?",
                    (str(proposal_id),),
                )

    def finish_execution_claim(self, proposal_id: str, status: str, detail: dict | None = None) -> None:
        """Persist the terminal/uncertain result without ever releasing the claim."""
        now = datetime.now(timezone.utc)
        encoded = json.dumps(detail or {}, default=str)
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                conn.execute(
                    """UPDATE trade_execution_claims SET status=%s,detail=%s::jsonb,updated_at=%s
                       WHERE proposal_id=%s""",
                    (str(status), encoded, now, str(proposal_id)),
                )
        else:
            with self._sqlite_connect() as conn:
                conn.execute(
                    """UPDATE trade_execution_claims SET status=?,detail=?,updated_at=?
                       WHERE proposal_id=?""",
                    (str(status), encoded, _iso(now), str(proposal_id)),
                )

    def save_proposal(self, proposal: TradeProposal) -> None:
        payload = self._serialize_proposal(proposal)
        now = datetime.now(timezone.utc)
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                conn.execute(
                    """INSERT INTO trade_proposals(
                        proposal_id, symbol, direction, setup_type, timeframe, status, payload, created_at, updated_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s)
                    ON CONFLICT(proposal_id) DO UPDATE SET
                        status=EXCLUDED.status,
                        payload=EXCLUDED.payload,
                        updated_at=NOW()""",
                    (
                        proposal.proposal_id,
                        proposal.symbol,
                        proposal.direction.value,
                        proposal.setup_type.value,
                        proposal.timeframe,
                        proposal.status.value,
                        json.dumps(payload, default=str),
                        _ensure_aware(proposal.timestamp),
                        now,
                    ),
                )
        else:
            with self._sqlite_connect() as conn:
                conn.execute(
                    """INSERT INTO trade_proposals(
                        proposal_id, symbol, direction, setup_type, timeframe, status, payload, created_at, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(proposal_id) DO UPDATE SET
                        status=excluded.status,
                        payload=excluded.payload,
                        updated_at=excluded.updated_at""",
                    (
                        proposal.proposal_id,
                        proposal.symbol,
                        proposal.direction.value,
                        proposal.setup_type.value,
                        proposal.timeframe,
                        proposal.status.value,
                        json.dumps(payload, default=str),
                        _iso(_ensure_aware(proposal.timestamp)),
                        _iso(now),
                    ),
                )

    def get_proposal(self, proposal_id: str) -> TradeProposal | None:
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                row = conn.execute(
                    "SELECT payload FROM trade_proposals WHERE proposal_id=%s", (proposal_id,)
                ).fetchone()
        else:
            with self._sqlite_connect() as conn:
                row = conn.execute(
                    "SELECT payload FROM trade_proposals WHERE proposal_id=?", (proposal_id,)
                ).fetchone()
        if not row:
            return None
        raw = row["payload"]
        data = json.loads(raw) if isinstance(raw, str) else raw
        return self._deserialize_proposal(data)

    def list_proposals(self, status: str | None = None, limit: int = 50) -> list[TradeProposal]:
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                if status:
                    rows = conn.execute(
                        "SELECT payload FROM trade_proposals WHERE status=%s ORDER BY created_at DESC LIMIT %s",
                        (status, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT payload FROM trade_proposals ORDER BY created_at DESC LIMIT %s", (limit,)
                    ).fetchall()
        else:
            with self._sqlite_connect() as conn:
                if status:
                    rows = conn.execute(
                        "SELECT payload FROM trade_proposals WHERE status=? ORDER BY created_at DESC LIMIT ?",
                        (status, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT payload FROM trade_proposals ORDER BY created_at DESC LIMIT ?", (limit,)
                    ).fetchall()
        out = []
        for row in rows:
            raw = row["payload"]
            data = json.loads(raw) if isinstance(raw, str) else raw
            out.append(self._deserialize_proposal(data))
        return out

    # ------------------------------------------------------------------
    # Runtime key-value state (peak equity, auto_mode, kill switch)
    # ------------------------------------------------------------------
    def set_state(self, key: str, value: Any) -> None:
        encoded = json.dumps(value, default=str)
        now = datetime.now(timezone.utc)
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                conn.execute(
                    """INSERT INTO trading_runtime_state(key, value, updated_at)
                       VALUES (%s, %s::jsonb, %s)
                       ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value, updated_at=NOW()""",
                    (key, encoded, now),
                )
        else:
            with self._sqlite_connect() as conn:
                conn.execute(
                    """INSERT INTO trading_runtime_state(key, value, updated_at)
                       VALUES (?,?,?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                    (key, encoded, _iso(now)),
                )

    def get_state(self, key: str, default: Any = None) -> Any:
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                row = conn.execute("SELECT value FROM trading_runtime_state WHERE key=%s", (key,)).fetchone()
        else:
            with self._sqlite_connect() as conn:
                row = conn.execute("SELECT value FROM trading_runtime_state WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        raw = row["value"]
        # PostgreSQL's JSONB adapter already decodes values into native Python
        # objects, including plain strings. Parsing those strings again breaks
        # ordinary text state such as ai_risk_pause_reason.
        if self.backend == "postgres" or not isinstance(raw, str):
            return raw
        # SQLite stores the JSON representation as TEXT. Retain compatibility
        # with older rows that contain a plain, non-JSON scalar.
        if not raw.strip():
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            log.warning(
                "SQLite runtime state key %s contains a legacy non-JSON value; returning text",
                key,
            )
            return raw

    @staticmethod
    def account_scope_id(account: Any) -> str | None:
        """Return a non-reversible identity for one broker account."""
        login = str(getattr(account, "login", "") or "").strip()
        server = str(getattr(account, "server", "") or "").strip().casefold()
        currency = str(getattr(account, "currency", "") or "").strip().upper()
        if not login or not server or not currency:
            return None
        identity = "|".join((server, login, currency))
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]

    def account_state_key(self, prefix: str, account: Any) -> str:
        """Build a durable runtime-state key isolated to a verified account."""
        scope = self.account_scope_id(account)
        if not scope:
            raise ValueError("Cannot scope trading state without MT5 server, login and currency.")
        return f"{prefix}:account:{scope}"

    def update_peak_equity(self, current_equity: float, account: Any | None = None) -> float:
        current = max(0.0, float(current_equity))
        if account is None or self.account_scope_id(account) is None:
            # Compatibility for older callers/tests without broker identity.
            prev = float(self.get_state("peak_equity", 0.0) or 0.0)
            peak = max(prev, current)
            if peak > prev:
                self.set_state("peak_equity", round(peak, 2))
            return peak

        state_key = self.account_state_key("peak_equity", account)
        previous_raw = self.get_state(state_key, None)
        if previous_raw is None:
            # Never import an unscoped high-water mark into a newly observed
            # account. Preserve it for audit, but initialise this account from
            # its own verified broker equity.
            legacy_peak = self.get_state("peak_equity", None)
            if legacy_peak is not None and self.get_state("peak_equity_legacy_unscoped", None) is None:
                self.set_state("peak_equity_legacy_unscoped", legacy_peak)
            peak = current
            self.set_state(state_key, round(peak, 2))
            scope = self.account_scope_id(account)
            self.set_state(f"account_risk_baseline:{scope}", {
                "server": str(getattr(account, "server", "") or ""),
                "login_suffix": str(getattr(account, "login", ""))[-4:],
                "currency": str(getattr(account, "currency", "") or ""),
                "initial_equity": round(current, 2),
                "created_at": datetime.now(timezone.utc).isoformat(),
                "method": "first verified observation for this server/login/currency",
            })
            log.info(
                "Initialised account-scoped XAUUSD equity high-water mark at %.2f "
                "for %s login ****%s; legacy global peak was not imported.",
                peak,
                getattr(account, "server", "unknown"),
                str(getattr(account, "login", ""))[-4:],
            )
        else:
            previous = max(0.0, float(previous_raw or 0.0))
            peak = max(previous, current)
            if peak > previous:
                self.set_state(state_key, round(peak, 2))

        # Keep the historical unscoped key as a display/compatibility mirror
        # only. All account-aware risk paths read the hashed account key above.
        self.set_state("peak_equity", round(peak, 2))
        return peak

    def _serialize_proposal(self, p: TradeProposal) -> dict[str, Any]:
        return {
            "proposal_id": p.proposal_id,
            "symbol": p.symbol,
            "direction": p.direction.value,
            "entry_price": p.entry_price,
            "stop_loss": p.stop_loss,
            "take_profit": p.take_profit,
            "position_size_lots": p.position_size_lots,
            "risk_amount_usd": p.risk_amount_usd,
            "risk_reward_ratio": p.risk_reward_ratio,
            "confidence": p.confidence,
            "reasoning": p.reasoning,
            "evidence": list(p.evidence),
            "conflicting_evidence": list(p.conflicting_evidence),
            "status": p.status.value,
            "rejection_reason": p.rejection_reason,
            "approved_by": p.approved_by,
            "approved_at": _iso(p.approved_at),
            "setup_type": p.setup_type.value,
            "timeframe": p.timeframe,
            "invalidation": p.invalidation,
            "contract_size": p.contract_size,
            "slippage_points": p.slippage_points,
            "timestamp": _iso(p.timestamp),
            "signal_id": p.technical_signal.signal_id if p.technical_signal else None,
            "atr": p.technical_signal.atr if p.technical_signal else 0.0,
            "market_condition": p.market_conditions.condition.value if p.market_conditions else None,
        }

    def _deserialize_proposal(self, data: dict[str, Any]) -> TradeProposal:
        from .types import TradeSignal
        sig = None
        if data.get("signal_id"):
            sig = TradeSignal(
                signal_id=str(data["signal_id"]),
                symbol=str(data["symbol"]),
                direction=TradeDirection(str(data["direction"])),
                entry_price=data.get("entry_price"),
                stop_loss=data.get("stop_loss"),
                take_profit=data.get("take_profit"),
                confidence=float(data.get("confidence") or 0.0),
                reasoning=str(data.get("reasoning") or ""),
                setup_type=SetupType(str(data.get("setup_type") or "setup")),
                timeframe=str(data.get("timeframe") or "M15"),
                invalidation=str(data.get("invalidation") or ""),
                atr=float(data.get("atr") or 0.0),
            )
        return TradeProposal(
            proposal_id=str(data["proposal_id"]),
            symbol=str(data["symbol"]),
            direction=TradeDirection(str(data["direction"])),
            entry_price=float(data["entry_price"]) if data.get("entry_price") is not None else None,
            stop_loss=float(data["stop_loss"]) if data.get("stop_loss") is not None else None,
            take_profit=float(data["take_profit"]) if data.get("take_profit") is not None else None,
            position_size_lots=float(data.get("position_size_lots") or 0.0),
            risk_amount_usd=float(data.get("risk_amount_usd") or 0.0),
            risk_reward_ratio=float(data.get("risk_reward_ratio") or 0.0),
            confidence=float(data.get("confidence") or 0.0),
            reasoning=str(data.get("reasoning") or ""),
            evidence=list(data.get("evidence") or []),
            technical_signal=sig,
            conflicting_evidence=list(data.get("conflicting_evidence") or []),
            status=TradeStatus(str(data.get("status") or "pending_approval")),
            rejection_reason=data.get("rejection_reason"),
            approved_by=data.get("approved_by"),
            approved_at=_parse_dt(data.get("approved_at")),
            setup_type=SetupType(str(data.get("setup_type") or "setup")),
            timeframe=str(data.get("timeframe") or "M15"),
            invalidation=str(data.get("invalidation") or ""),
            contract_size=float(data.get("contract_size") or 100.0),
            slippage_points=float(data.get("slippage_points") or 0.0),
            timestamp=_parse_dt(data.get("timestamp")),
        )

    def _row_to_record(self, row: dict[str, Any]) -> TradeRecord:
        meta = row.get("metadata")
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except Exception:
                meta = {}
        return TradeRecord(
            trade_id=str(row["trade_id"]),
            proposal_id=str(row["proposal_id"]) if row.get("proposal_id") else None,
            signal_id=str(row["signal_id"]) if row.get("signal_id") else None,
            symbol=str(row["symbol"]),
            direction=TradeDirection(str(row["direction"])),
            entry_price=float(row["entry_price"]) if row.get("entry_price") is not None else None,
            stop_loss=float(row["stop_loss"]) if row.get("stop_loss") is not None else None,
            take_profit=float(row["take_profit"]) if row.get("take_profit") is not None else None,
            position_size_lots=float(row["position_size_lots"]),
            risk_amount_usd=float(row.get("risk_amount_usd") or 0.0),
            status=TradeStatus(str(row["status"])),
            broker_order_id=str(row["broker_order_id"]) if row.get("broker_order_id") else None,
            broker_position_ticket=str(row["broker_position_ticket"]) if row.get("broker_position_ticket") else None,
            open_order_id=str(row["open_order_id"]) if row.get("open_order_id") else None,
            close_price=float(row["close_price"]) if row.get("close_price") is not None else None,
            pnl_usd=float(row["pnl_usd"]) if row.get("pnl_usd") is not None else None,
            pnl_pips=float(row["pnl_pips"]) if row.get("pnl_pips") is not None else None,
            duration_minutes=int(row["duration_minutes"]) if row.get("duration_minutes") is not None else None,
            exit_reason=str(row["exit_reason"]) if row.get("exit_reason") else None,
            rejection_reason=str(row["rejection_reason"]) if row.get("rejection_reason") else None,
            created_at=_parse_dt(row.get("created_at")),
            submitted_at=_parse_dt(row.get("submitted_at")),
            filled_at=_parse_dt(row.get("filled_at")),
            closed_at=_parse_dt(row.get("closed_at")),
            metadata=meta or {},
        )

    # ------------------------------------------------------------------
    # Performance metrics
    # ------------------------------------------------------------------
    async def compute_metrics(
        self,
        period_start: datetime | None = None,
        period_end: datetime | None = None,
        initial_equity: float | None = None,
    ) -> PerformanceMetrics:
        settings = get_settings()
        if settings.broker_type == "mt5_demo":
            # Real-account analytics must originate from persisted MT5 history
            # deals, not local proposal/order rows that may be incomplete.
            from .mt5_sync import compute_mt5_metrics_from_deals

            sync_state = self.get_state("mt5_sync_status", {}) or {}
            account_snapshot = sync_state.get("account") if isinstance(sync_state, dict) else None
            open_ids = (
                sync_state.get("open_position_ids", [])
                if isinstance(sync_state, dict) else []
            )
            deals = self.get_mt5_deals(symbol="XAUUSD")
            baseline = (
                initial_equity
                or self.get_state("mt5_sync_initial_equity", None)
                or settings.backtest_initial_equity
            )
            return compute_mt5_metrics_from_deals(
                deals=deals,
                open_position_ids=open_ids,
                period_start=period_start,
                period_end=period_end,
                initial_equity=float(baseline),
                account_snapshot=account_snapshot,
            )

        records = await self.get_all(limit=10000)
        return compute_metrics_from_records(
            records,
            period_start=period_start,
            period_end=period_end,
            initial_equity=initial_equity or settings.backtest_initial_equity,
        )

    def save_snapshot(self, metrics: PerformanceMetrics) -> None:
        encoded = json.dumps(metrics.to_dict())
        if self.backend == "postgres":
            with self._pg_connect() as conn:
                conn.execute(
                    "INSERT INTO performance_snapshots(period_start, period_end, metrics) VALUES (%s,%s,%s::jsonb)",
                    (metrics.period_start, metrics.period_end, encoded),
                )
        else:
            with self._sqlite_connect() as conn:
                conn.execute(
                    "INSERT INTO performance_snapshots(period_start, period_end, metrics, created_at) VALUES (?,?,?,?)",
                    (_iso(metrics.period_start), _iso(metrics.period_end), encoded, _iso(datetime.now(timezone.utc))),
                )
