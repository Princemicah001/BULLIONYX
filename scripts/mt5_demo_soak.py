#!/usr/bin/env python3
"""Read-only MT5 demo endurance/soak test; this script never submits an order.

Default duration is 72 hours. It repeatedly checks the demo account, XAUUSD
quote/candles, open position/order snapshots, history access and journal
availability. It deliberately disconnects/reconnects at a fixed cadence to
exercise transport recovery.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gie.config import get_settings
from gie.trading.broker import MT5Broker, create_broker
from gie.trading.journal import TradeJournal
from gie.trading.mt5_sync import MT5TradeSynchronizer

LOG = logging.getLogger("bullionyx.mt5_soak")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def encode(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "value"):
        return value.value
    if hasattr(value, "__dict__"):
        return value.__dict__
    return str(value)


async def run_soak(hours: float, interval: float, reconnect_every: int, max_errors: int) -> int:
    settings = get_settings()
    if settings.broker_type != "mt5_demo":
        raise RuntimeError("Read-only soak requires BROKER_TYPE=mt5_demo.")
    if settings.allow_live_trading:
        raise RuntimeError("ALLOW_LIVE_TRADING must remain false.")
    if settings.mt5_symbol != "XAUUSD" or settings.mt5_symbols != ["XAUUSD"]:
        raise RuntimeError("BULLIONYX soak only accepts the canonical XAUUSD symbol.")

    broker = create_broker("mt5_demo", symbol="XAUUSD")
    if not isinstance(broker, MT5Broker) or not broker.demo_only:
        raise RuntimeError("A demo-only MT5Broker adapter is required.")

    journal = TradeJournal()
    second_journal = TradeJournal()
    if journal.backend != second_journal.backend:
        raise RuntimeError("Journal backend changed between instances; refusing endurance run.")
    synchronizer = MT5TradeSynchronizer(broker=broker, journal=journal, settings=settings)

    out_dir = settings.reports_dir / "soak"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = now_utc().strftime("%Y%m%dT%H%M%SZ")
    event_path = out_dir / f"mt5_readonly_soak_{stamp}.jsonl"
    report_path = out_dir / f"mt5_readonly_soak_{stamp}_report.json"

    def record(event: dict[str, Any]) -> None:
        with event_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, default=encode, ensure_ascii=False) + "\n")
            handle.flush()

    started = now_utc()
    deadline = time.monotonic() + hours * 3600
    cycles = errors = consecutive_errors = reconnects = 0
    last_error = None
    initial_account = None
    final_account = None
    reason = "duration_completed"
    try:
        await broker.connect()
        initial_account = await broker.get_account()
        initial_sync = await synchronizer.sync_once()
        if initial_sync.get("status") != "healthy":
            raise RuntimeError(f"MT5 history sync is not healthy: {initial_sync}")
        if str(initial_account.server or "").casefold() != str(settings.mt5_server or "").casefold():
            raise RuntimeError(
                f"Connected to unexpected MT5 server {initial_account.server!r}; "
                f"expected {settings.mt5_server!r}."
            )
        while time.monotonic() < deadline:
            at = now_utc()
            try:
                if not await broker.is_connected():
                    await broker.connect()
                    reconnects += 1
                account = await broker.get_account()
                sync_status = await synchronizer.sync_once()
                if sync_status.get("status") != "healthy":
                    raise RuntimeError(f"MT5 history sync is degraded: {sync_status}")
                terminal = await broker.get_terminal_status()
                quote = await broker.get_price("XAUUSD")
                spec = await broker.get_instrument_spec("XAUUSD")
                candles = await broker.get_candles("XAUUSD", timeframe="M1", count=60)
                positions = await broker.get_positions("XAUUSD")
                orders = await broker.get_orders("XAUUSD")
                deals = await broker.get_history_deals(
                    start_time=at - timedelta(hours=24),
                    end_time=at + timedelta(minutes=1),
                    symbol="XAUUSD",
                )
                if account.server != initial_account.server:
                    raise RuntimeError("MT5 server identity changed during soak.")
                if not terminal.get("connected"):
                    raise RuntimeError("MT5 terminal heartbeat reports disconnected.")
                if quote.is_stale(settings.max_tick_age_seconds):
                    raise RuntimeError("XAUUSD quote is stale.")
                if not spec.trade_allowed:
                    raise RuntimeError("Broker reports XAUUSD trading disabled.")
                if len(candles) < 50:
                    raise RuntimeError(f"Insufficient M1 candles: {len(candles)}.")
                # A harmless journal read detects lost local/DB connectivity without
                # making any broker-side order or position mutation.
                journal.get_state("mt5_sync_status", {})
                journal.get_mt5_deals(symbol="XAUUSD")
                final_account = account
                cycles += 1
                consecutive_errors = 0
                record({
                    "event": "heartbeat",
                    "at": at.isoformat(),
                    "cycle": cycles,
                    "server": account.server,
                    "equity": account.equity,
                    "balance": account.balance,
                    "quote": {"bid": quote.bid, "ask": quote.ask, "timestamp": quote.timestamp},
                    "candle_count": len(candles),
                    "positions": len(positions),
                    "pending_orders": len(orders),
                    "history_deals_24h": len(deals),
                    "journal_backend": journal.backend,
                    "mt5_history_sync": sync_status,
                    "terminal": terminal,
                    "orders_submitted_by_soak": 0,
                })
                if reconnect_every > 0 and cycles % reconnect_every == 0:
                    await broker.disconnect()
                    await broker.connect()
                    reconnects += 1
            except Exception as exc:
                errors += 1
                consecutive_errors += 1
                last_error = f"{type(exc).__name__}: {exc}"
                record({
                    "event": "heartbeat_error",
                    "at": at.isoformat(),
                    "cycle": cycles,
                    "consecutive_errors": consecutive_errors,
                    "error": last_error,
                })
                LOG.exception("MT5 read-only soak heartbeat failed")
                if consecutive_errors >= max_errors:
                    reason = "consecutive_error_limit"
                    break
                try:
                    if await broker.is_connected():
                        await broker.disconnect()
                    await broker.connect()
                    reconnects += 1
                except Exception:
                    LOG.exception("MT5 reconnect attempt failed")
            await asyncio.sleep(min(interval, max(0.0, deadline - time.monotonic())))
    finally:
        try:
            await broker.disconnect()
        except Exception:
            LOG.exception("MT5 disconnect failed at end of soak")

    report = {
        "started_at": started.isoformat(),
        "finished_at": now_utc().isoformat(),
        "requested_hours": hours,
        "cycles": cycles,
        "errors": errors,
        "reconnects": reconnects,
        "consecutive_error_limit": max_errors,
        "stop_reason": reason,
        "last_error": last_error,
        "initial_equity": getattr(initial_account, "equity", None),
        "final_equity": getattr(final_account, "equity", None),
        "journal_backend": journal.backend,
        "symbol": "XAUUSD",
        "orders_submitted": 0,
        "mode": "read_only_demo_endurance",
        "event_log": str(event_path),
    }
    report_path.write_text(json.dumps(report, indent=2, default=encode), encoding="utf-8")
    LOG.info("Read-only MT5 soak finished: %s", report)
    return 0 if reason == "duration_completed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=float, default=72.0)
    parser.add_argument("--interval-seconds", type=float, default=10.0)
    parser.add_argument("--reconnect-every", type=int, default=60)
    parser.add_argument("--max-consecutive-errors", type=int, default=5)
    args = parser.parse_args()
    if not 0 < args.hours <= 168:
        raise SystemExit("--hours must be greater than 0 and at most 168.")
    if not 1 <= args.interval_seconds <= 300:
        raise SystemExit("--interval-seconds must be between 1 and 300.")
    if args.reconnect_every < 0 or args.max_consecutive_errors < 1:
        raise SystemExit("Reconnect cadence must be >=0 and error limit >=1.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(asyncio.run(run_soak(
        args.hours, args.interval_seconds, args.reconnect_every, args.max_consecutive_errors
    )))
