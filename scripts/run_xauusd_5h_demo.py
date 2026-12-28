#!/usr/bin/env python3
"""Persistent XAUUSD-only autonomous MT5 demo trader.

Runs until an account-owner stop request or an optional --hours deadline.
It logs analysis/execution activity and closes only positions opened by this
session during orderly shutdown.
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gie.config import apply_autonomous_demo_profile, get_settings
from gie.db import connect
from gie.market_intelligence import (
    sync_cftc_gold,
    sync_fred,
    sync_gdelt_news,
    sync_twelve_data,
)
from gie.trading.broker import MT5Broker, create_broker
from gie.trading.journal import TradeJournal
from gie.trading.runner import AutonomousTrader
from gie.trading.ai_analyst import AITradingAnalyst, record_activity
from gie.trading.news_guard import sync_official_economic_calendar
from gie.trading.mt5_sync import MT5TradeSynchronizer
from gie.trading.types import TradeStatus

LOG = logging.getLogger("bullionyx.overnight")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def json_default(value: Any):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "value"):
        return value.value
    return str(value)


def write_jsonl(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False, default=json_default) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def configure_logging(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)sZ %(levelname)s %(name)s: %(message)s")
    formatter.converter = time.gmtime
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in (logging.StreamHandler(sys.stdout), logging.FileHandler(path, encoding="utf-8")):
        handler.setFormatter(formatter)
        root.addHandler(handler)


def start_sleep_inhibitor() -> subprocess.Popen:
    """Hold a systemd sleep inhibitor for the full unattended session."""
    executable = shutil.which("systemd-inhibit")
    if not executable:
        raise RuntimeError(
            "systemd-inhibit is unavailable. Install/enable systemd-logind before "
            "an unattended five-hour run; the process must not be suspended."
        )
    process = subprocess.Popen(
        [
            executable,
            "--what=sleep",
            "--mode=block",
            "--why=BULLIONYX XAUUSD demo trial is active",
            "sleep",
            "infinity",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    time.sleep(0.25)
    if process.poll() is not None:
        raise RuntimeError(
            "Could not acquire the system sleep inhibitor. Refusing to start "
            "an unattended session that may be suspended."
        )
    return process


def stop_sleep_inhibitor(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def fundamental_preflight() -> dict[str, Any]:
    """Report macro/news coverage honestly; broker candles + Groq web search are hard gates."""
    now = utc_now()
    required = {
        "DFII10": 14,
        "DTWEXBGS": 14,
        "DFF": 14,
        "VIXCLS": 14,
        "CPIAUCSL": 180,
        "UNRATE": 180,
    }
    rows, cot, news = [], None, None
    database_status = "connected"
    try:
        with connect() as conn:
            rows = conn.execute(
                """SELECT series_id, MAX(observed_at) AS latest
                     FROM market_observations
                    WHERE provider='fred' AND series_id = ANY(%s)
                    GROUP BY series_id""",
                (list(required),),
            ).fetchall()
            cot = conn.execute(
                """SELECT MAX(observed_at) AS latest
                     FROM market_observations
                    WHERE provider='cftc'
                      AND series_id LIKE 'GOLD:%:noncommercial_net'"""
            ).fetchone()
            news = conn.execute(
                """SELECT COUNT(*) AS n, MAX(published_at) AS latest
                     FROM market_news
                    WHERE provider='gdelt'
                      AND published_at >= NOW() - INTERVAL '7 days'"""
            ).fetchone()
    except Exception as exc:
        database_status = f"unavailable: {type(exc).__name__}: {exc}"

    latest = {row["series_id"]: row["latest"] for row in rows}
    fresh, stale = {}, {}
    for series, max_age_days in required.items():
        stamp = latest.get(series)
        if stamp is None:
            stale[series] = "missing"
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (now - stamp).total_seconds() / 86400.0)
        if age_days <= max_age_days:
            fresh[series] = stamp.isoformat()
        else:
            stale[series] = f"{age_days:.1f} days old"

    news_count = int(news["n"] or 0) if news else 0
    news_latest = news["latest"] if news else None
    if news_latest is not None and news_latest.tzinfo is None:
        news_latest = news_latest.replace(tzinfo=timezone.utc)
    cot_latest = cot["latest"] if cot else None
    if cot_latest is not None and cot_latest.tzinfo is None:
        cot_latest = cot_latest.replace(tzinfo=timezone.utc)

    essential = {"DFII10", "DTWEXBGS", "DFF"}
    missing_essential = sorted(essential - set(fresh))
    return {
        "status": "complete" if not missing_essential and news_count else "degraded",
        "database": database_status,
        "fresh_fred": fresh,
        "stale_or_missing_fred": stale,
        "missing_essential_macro": missing_essential,
        "gdelt_articles_last_7d": news_count,
        "gdelt_latest": news_latest.isoformat() if news_latest else None,
        "cftc_latest": cot_latest.isoformat() if cot_latest else None,
        "interpretation": (
            "Macro observations are supporting context, not real-time prices. "
            "Missing series are explicitly disclosed to the AI analyst."
        ),
    }


async def refresh_external_data(stop: asyncio.Event, events: Path) -> None:
    """Refresh news/price context periodically; provider errors are logged."""
    next_fred = time.monotonic() + 7200
    next_cftc = time.monotonic() + 14400
    next_gdelt = time.monotonic() + 300
    next_twelve_data = time.monotonic() + 1800
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=20)
            return
        except asyncio.TimeoutError:
            pass
        now = time.monotonic()
        tasks = []
        if now >= next_gdelt:
            tasks.append(("gdelt", sync_gdelt_news()))
            next_gdelt = now + max(60, int(get_settings().ai_news_poll_seconds))
        if now >= next_twelve_data:
            tasks.append(("twelve_data", sync_twelve_data(outputsize=250)))
            next_twelve_data = now + 1800
        if now >= next_fred:
            tasks.append(("fred", sync_fred((utc_now() - timedelta(days=365)).date().isoformat())))
            next_fred = now + 7200
        if now >= next_cftc:
            tasks.append(("cftc", sync_cftc_gold()))
            next_cftc = now + 14400
        for name, task in tasks:
            try:
                result = await task
                write_jsonl(events, {
                    "event": "external_data_refresh",
                    "provider": name,
                    "at": utc_now().isoformat(),
                    "result": result,
                })
                LOG.info("External data refresh %s: %s", name, result.get("status"))
            except Exception as exc:
                write_jsonl(events, {
                    "event": "external_data_refresh_error",
                    "provider": name,
                    "at": utc_now().isoformat(),
                    "error": f"{type(exc).__name__}: {exc}",
                })
                LOG.exception("External data refresh failed: %s", name)


async def close_session_positions(runner: AutonomousTrader, journal: TradeJournal,
                                  trade_ids: set[str], events: Path) -> None:
    """Close only positions whose trade IDs were opened by this run."""
    try:
        await runner.execution.monitor_positions()
    except Exception:
        LOG.exception("Final broker reconciliation failed")

    for trade_id in sorted(trade_ids):
        try:
            record = await journal.get_by_id(trade_id)
            if record and record.status == TradeStatus.OPEN and str(record.symbol).upper().replace("/", "").startswith("XAUUSD"):
                closed = await runner.execution.close_position(
                    trade_id, reason="account_owner_stop_or_scheduled_end"
                )
                write_jsonl(events, {
                    "event": "session_end_close",
                    "at": utc_now().isoformat(),
                    "trade_id": trade_id,
                    "result": (
                        {
                            "status": closed.status.value,
                            "pnl_usd": closed.pnl_usd,
                            "close_price": closed.close_price,
                            "exit_reason": closed.exit_reason,
                        } if closed else {"status": "not_closed"}
                    ),
                })
        except Exception as exc:
            LOG.exception("Could not close session trade %s", trade_id)
            write_jsonl(events, {
                "event": "session_end_close_error",
                "at": utc_now().isoformat(),
                "trade_id": trade_id,
                "error": f"{type(exc).__name__}: {exc}",
            })


async def main(hours: float, poll_seconds: float, preflight_only: bool = False) -> int:
    settings = get_settings()
    if settings.broker_type != "mt5_demo":
        raise RuntimeError("BROKER_TYPE must be mt5_demo.")
    if settings.allow_live_trading:
        raise RuntimeError("ALLOW_LIVE_TRADING must remain false.")
    if settings.mt5_symbols != ["XAUUSD"] or settings.mt5_symbol != "XAUUSD":
        raise RuntimeError("This runner is restricted to XAUUSD only.")
    if not settings.ai_trader_enabled:
        raise RuntimeError("AI_TRADER_ENABLED must be true; the fixed-rule-only runner is not permitted for this session.")
    if not AITradingAnalyst(settings).configured:
        raise RuntimeError(
            "Configure exactly one GROQ_API_KEY (or the legacy LLM_API_KEY). "
            "Multiple Groq account credentials are not pooled by BULLIONYX."
        )
    if os.getenv("BULLIONYX_ENABLE_DEMO_TRADING", "").strip().lower() not in {"1", "true", "yes", "on"}:
        raise RuntimeError(
            "Demo writes are disabled. Set BULLIONYX_ENABLE_DEMO_TRADING=true "
            "in the project-root .env file or export it in this shell."
        )
    if os.getenv("BULLIONYX_ENABLE_AUTONOMOUS_DEMO", "").strip().lower() not in {"1", "true", "yes", "on"}:
        raise RuntimeError(
            "Autonomous demo mode is disabled. Set BULLIONYX_ENABLE_AUTONOMOUS_DEMO=true "
            "in the project-root .env file or export it in this shell."
        )

    stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    out_dir = settings.data_dir / "overnight"
    log_path = out_dir / f"xauusd_ai_{stamp}.log"
    events_path = out_dir / f"xauusd_ai_{stamp}.jsonl"
    report_path = out_dir / f"xauusd_ai_{stamp}_report.json"
    configure_logging(log_path)

    lock_path = out_dir / "xauusd_ai_session.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_handle = lock_path.open("w")
    try:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise RuntimeError("Another BULLIONYX autonomous XAUUSD runner is already active.") from exc

    # Owner-authorised aggressive profile is scoped to MT5 demo only.
    apply_autonomous_demo_profile(settings)

    broker = create_broker(symbol="XAUUSD")
    if not isinstance(broker, MT5Broker) or not broker.demo_only:
        raise RuntimeError("A demo-only MT5 broker is required.")
    journal = TradeJournal()
    existing_session = journal.get_state("ai_session_status", {})
    if isinstance(existing_session, dict) and existing_session.get("active"):
        raise RuntimeError(
            "An autonomous XAUUSD session is already marked active in the shared journal. "
            "Reconcile/stop that session before launching another."
        )
    if journal.get_state("emergency_shutdown", False):
        raise RuntimeError("Emergency shutdown is active in the shared journal.")
    analyst = AITradingAnalyst(settings, journal=journal)
    mt5_synchronizer = MT5TradeSynchronizer(broker=broker, journal=journal, settings=settings)
    runner = AutonomousTrader(
        broker=broker,
        journal=journal,
        mode="both",
        symbols=["XAUUSD"],
        poll_seconds=poll_seconds,
        auto_execute=True,
        settings=settings,
    )

    stop_refresh = asyncio.Event()
    refresh_task = None
    connected_here = False
    session_trade_ids: set[str] = set()
    cycles = 0
    proposals = 0
    no_trade = 0
    executions = 0
    errors = 0
    consecutive_outer_errors = 0
    started = utc_now()
    deadline = time.monotonic() + hours * 3600 if hours > 0 else None
    initial_balance = None
    initial_equity = None
    external_snapshot: dict[str, Any] = {}
    sleep_inhibitor: subprocess.Popen | None = None

    try:
        if not preflight_only:
            sleep_inhibitor = start_sleep_inhibitor()
            LOG.info("System sleep inhibitor acquired for the entire trial.")
        await broker.connect()
        connected_here = True
        account = await broker.get_account()
        if str(account.server or "").casefold() != str(settings.mt5_server or "").casefold():
            raise RuntimeError(f"Wrong MT5 server: {account.server!r}; expected {settings.mt5_server!r}.")
        if not account.trade_allowed:
            raise RuntimeError("MT5 account trade permission is disabled.")
        existing_positions = await broker.get_positions("XAUUSD")
        existing_orders = await broker.get_orders("XAUUSD")
        if existing_positions or existing_orders:
            raise RuntimeError(
                "Existing XAUUSD positions or pending orders detected. "
                "Reconcile them before starting an isolated unattended session."
            )

        terminal = await broker.get_terminal_status()
        if not terminal.get("connected") or not terminal.get("trade_allowed") or terminal.get("tradeapi_disabled"):
            raise RuntimeError(
                "MT5 terminal has Algo Trading/API disabled. Enable Algo Trading in MT5 first. "
                f"Terminal status: {terminal}"
            )

        quote = await broker.get_price("XAUUSD")
        spec = await broker.get_instrument_spec("XAUUSD")
        if not spec.trade_allowed:
            raise RuntimeError("Broker has disabled trading on XAUUSD.")
        if quote.spread_points > settings.max_spread_points:
            raise RuntimeError(
                f"Current gold spread {quote.spread_points:.1f} exceeds "
                f"limit {settings.max_spread_points:.1f}."
            )
        candle_counts = {}
        for tf in ("M5", "M15", "H1", "H4"):
            bars = await broker.get_candles("XAUUSD", timeframe=tf, count=120)
            candle_counts[tf] = len(bars)
            if len(bars) < 60:
                raise RuntimeError(f"Insufficient fresh {tf} broker candles: {len(bars)}.")

        # Refresh source data before assessing fundamental readiness.
        initial_sync = {}
        for name, task in (
            ("fred", sync_fred((utc_now() - timedelta(days=365)).date().isoformat())),
            ("gdelt", sync_gdelt_news()),
            ("cftc", sync_cftc_gold()),
            ("twelve_data", sync_twelve_data(outputsize=500)),
        ):
            try:
                initial_sync[name] = await task
            except Exception as exc:
                initial_sync[name] = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
                LOG.exception("Initial %s sync failed", name)

        news_calendar_preflight = await sync_official_economic_calendar(journal, force=True)
        if news_calendar_preflight.get("status") != "ok":
            raise RuntimeError(
                "Official BLS/BEA/Federal Reserve calendar is unavailable or could not be parsed. "
                "Autonomous demo entries remain disabled until all calendar sources pass. "
                + str(news_calendar_preflight.get("error") or news_calendar_preflight.get("provider_results"))
            )
        external_snapshot = fundamental_preflight()
        ai_preflight = await analyst.preflight()
        initial_mt5_sync = await mt5_synchronizer.sync_once()
        if initial_mt5_sync.get("status") != "healthy":
            raise RuntimeError(
                "MT5 broker-history reconciliation did not reach a healthy state; "
                "autonomous entries are blocked. " + str(initial_mt5_sync.get("positions_missing_history"))
            )

        initial_balance = account.balance
        initial_equity = account.equity

        preflight = {
            "event": "session_started",
            "at": started.isoformat(),
            "deadline": (started + timedelta(hours=hours)).isoformat() if hours > 0 else None,
            "server": account.server,
            "balance": account.balance,
            "equity": account.equity,
            "terminal": terminal,
            "symbol": "XAUUSD",
            "quote": {
                "bid": quote.bid, "ask": quote.ask,
                "spread_points": quote.spread_points,
                "timestamp": quote.timestamp.isoformat(),
            },
            "candles": candle_counts,
            "instrument": {
                "digits": spec.digits, "point": spec.point,
                "contract_size": spec.contract_size,
                "min_lot": spec.min_lot, "lot_step": spec.lot_step,
            },
            "fundamentals": external_snapshot,
            "news_calendar": news_calendar_preflight,
            "mt5_history_sync": initial_mt5_sync,
            "ai_preflight": ai_preflight,
            "initial_external_sync": initial_sync,
            "risk_settings": {
                "profile": settings.autonomous_demo_risk_profile,
                "risk_per_trade_pct": settings.max_risk_per_trade_pct,
                "daily_profit_target_pct": settings.daily_profit_target_pct,
                "minimum_model_conviction": settings.ai_min_confidence,
                "strategy_confirmation_required": settings.require_strategy_confirmation,
                "daily_loss_pct": settings.max_daily_loss_pct,
                "max_drawdown_pct": settings.max_drawdown_pct,
                "max_positions": settings.max_simultaneous_positions,
                "max_positions_per_symbol": settings.max_positions_per_symbol,
                "max_total_exposure_pct": settings.max_total_exposure_pct,
                "min_rr": settings.min_risk_reward_ratio,
                "max_spread_points": settings.max_spread_points,
                "max_slippage_points": settings.max_slippage_points,
                "mandatory_stop_loss": settings.mandatory_stop_loss,
            },
        }
        write_jsonl(events_path, preflight)
        if preflight_only:
            write_jsonl(events_path, {
                "event": "preflight_only_passed",
                "at": utc_now().isoformat(),
                "account_server": account.server,
                "symbol": "XAUUSD",
                "ai_preflight": ai_preflight,
                "terminal": terminal,
                "quote": preflight["quote"],
                "candles": candle_counts,
                "groq_pool": analyst.pool_status(),
                "note": "No trade was submitted in preflight-only mode.",
            })
            LOG.info(
                "PRE-FLIGHT PASSED. Verified MT5 demo identity, terminal permissions, "
                "XAUUSD market data, the selected Groq account/model, browser research "
                "and structured trade-decision output. No trade was submitted."
            )
            return 0

        LOG.info("Autonomous XAUUSD demo trader starting. Account=%s equity=%.2f duration=%s", account.server, account.equity, f"{hours:.2f}h" if hours > 0 else "until owner stop")
        LOG.info("Terminal Algo Trading confirmed. XAUUSD candles=%s. Fundamentals=%s",
                 candle_counts, sorted(external_snapshot["fresh_fred"]))

        journal.set_state("ai_session_status", {
            "active": True,
            "started_at": started.isoformat(),
            "deadline": (started + timedelta(hours=hours)).isoformat() if hours > 0 else None,
            "symbol": "XAUUSD",
            "mode": "groq_ai_primary",
            "auto_execute": True,
            "trades_executed": 0,
            "analysis_cycles": 0,
            "last_status": "AI analyst active",
        })
        journal.set_state("ai_pause_entries", False)
        journal.set_state("ai_stop_session", False)
        journal.set_state("ai_session_trade_ids", [])
        record_activity(journal, {
            "category": "SYSTEM",
            "title": "Autonomous XAUUSD AI demo session started",
            "message": (
                f"Groq {settings.llm_model}; verified web research and structured output passed. "
                f"MT5 server={account.server}. "
                + (f"Optional time limit: {hours:.2f} hours." if deadline else "Session will run until the account owner stops it.")
            ),
            "status": "running",
        })
        refresh_task = asyncio.create_task(refresh_external_data(stop_refresh, events_path))
        runner.status.running = True
        runner.status.started_at = started.isoformat()

        while deadline is None or time.monotonic() < deadline:
            if journal.get_state("ai_stop_session", False):
                LOG.info("Account owner requested orderly session stop.")
                write_jsonl(events_path, {"event": "owner_stop_requested", "at": utc_now().isoformat()})
                break
            if journal.get_state("emergency_shutdown", False) or settings.emergency_shutdown:
                LOG.error("Emergency shutdown requested by account owner.")
                write_jsonl(events_path, {"event": "emergency_stop_requested", "at": utc_now().isoformat()})
                break
            cycle_started = utc_now()
            try:
                if not await broker.is_connected():
                    await broker.connect()
                mt5_sync_result = await mt5_synchronizer.sync_once()
                write_jsonl(events_path, {
                    "event": "mt5_history_sync",
                    "at": utc_now().isoformat(),
                    "result": mt5_sync_result,
                })
                result = await runner.run_cycle()
                cycles += 1
                session_state = journal.get_state("ai_session_status", {})
                if not isinstance(session_state, dict):
                    session_state = {}
                session_state.update({
                    "active": True,
                    "analysis_cycles": cycles,
                    "trades_executed": runner.status.trades_executed,
                    "trades_rejected": runner.status.trades_rejected,
                    "last_cycle_at": cycle_started.isoformat(),
                    "last_status": (
                        "Entry scanning paused by account owner"
                        if journal.get_state("ai_pause_entries", False)
                        else "AI analyst monitoring XAUUSD"
                    ),
                    "latest_analysis": journal.get_state("ai_latest_analysis", {}),
                })
                journal.set_state("ai_session_status", session_state)
                if result.get("status") == "halted" or result.get("halted"):
                    write_jsonl(events_path, {
                        "event": "risk_or_emergency_halt",
                        "at": utc_now().isoformat(),
                        "result": result,
                    })
                    LOG.error("Runner halted by a safety gate: %s", result)
                    break
                consecutive_outer_errors = 0
                cycle_proposals = result.get("proposals", [])
                proposals += len(cycle_proposals)
                no_trade += sum(1 for p in cycle_proposals if p.get("direction") == "no_trade")
                cycle_execs = result.get("executions", [])
                executions += len(cycle_execs)

                for item in cycle_execs:
                    if item.get("status") == "open" and item.get("trade_id"):
                        session_trade_ids.add(str(item["trade_id"]))

                write_jsonl(events_path, {
                    "event": "analysis_cycle",
                    "cycle": cycles,
                    "at": cycle_started.isoformat(),
                    "result": result,
                    "runner_status": runner.status.to_dict(),
                })
                if result.get("error") or runner.status.consecutive_errors:
                    errors += 1
                if cycles % 6 == 0:
                    account_now = await broker.get_account()
                    LOG.info(
                        "Progress: cycles=%d proposals=%d executions=%d equity=%.2f runner_errors=%d",
                        cycles, proposals, executions, account_now.equity,
                        runner.status.consecutive_errors,
                    )
                if runner.status.consecutive_errors >= 8:
                    raise RuntimeError(
                        "Stopping after 8 consecutive runner errors: "
                        + str(runner.status.last_error)
                    )
            except Exception as exc:
                errors += 1
                consecutive_outer_errors += 1
                write_jsonl(events_path, {
                    "event": "runner_error",
                    "at": utc_now().isoformat(),
                    "error": f"{type(exc).__name__}: {exc}",
                })
                LOG.exception("Session cycle failed")
                if runner.status.consecutive_errors >= 8 or consecutive_outer_errors >= 8:
                    LOG.critical("Stopping after repeated errors; session will reconcile and close its own positions.")
                    break

            remaining = (deadline - time.monotonic()) if deadline is not None else poll_seconds
            if remaining > 0:
                await asyncio.sleep(min(max(1.0, poll_seconds), remaining))

        stop_refresh.set()
        if refresh_task:
            await refresh_task

        if not await broker.is_connected():
            await broker.connect()

        # Reconcile broker SL/TP closures, then orderly-stop only positions
        # opened by this session. An emergency stop never submits fresh closes.
        emergency_active = (
            bool(settings.emergency_shutdown)
            or bool(journal.get_state("emergency_shutdown", False))
        )
        if emergency_active:
            LOG.critical(
                "Emergency stop is active. No additional close orders will be sent; "
                "inspect any remaining XAUUSD positions and rely on their broker-side SL/TP."
            )
            write_jsonl(events_path, {
                "event": "emergency_stop_no_auto_close",
                "at": utc_now().isoformat(),
                "session_trade_ids": sorted(session_trade_ids),
            })
        else:
            await close_session_positions(runner, journal, session_trade_ids, events_path)
        final_account = await broker.get_account()
        records = [await journal.get_by_id(tid) for tid in sorted(session_trade_ids)]
        records = [record for record in records if record is not None]
        closed_records = [record for record in records if record.status == TradeStatus.CLOSED]
        open_records = [record for record in records if record.status == TradeStatus.OPEN]
        realized_pnl = round(sum(float(record.pnl_usd or 0.0) for record in closed_records), 2)

        report = {
            "started_at": started.isoformat(),
            "finished_at": utc_now().isoformat(),
            "duration_hours": round((utc_now() - started).total_seconds() / 3600.0, 3),
            "account_server": account.server,
            "symbol": "XAUUSD",
            "initial_balance": initial_balance,
            "initial_equity": initial_equity,
            "final_balance": final_account.balance,
            "final_equity": final_account.equity,
            "equity_change_usd": round(final_account.equity - float(initial_equity or 0), 2),
            "analysis_cycles": cycles,
            "proposals": proposals,
            "no_trade_proposals": no_trade,
            "execution_records": executions,
            "session_trade_ids": sorted(session_trade_ids),
            "closed_trades": len(closed_records),
            "open_trades_remaining": len(open_records),
            "realized_pnl_usd_from_session_records": realized_pnl,
            "trades": [
                {
                    "trade_id": record.trade_id,
                    "direction": record.direction.value,
                    "status": record.status.value,
                    "entry": record.entry_price,
                    "exit": record.close_price,
                    "sl": record.stop_loss,
                    "tp": record.take_profit,
                    "lots": record.position_size_lots,
                    "pnl_usd": record.pnl_usd,
                    "exit_reason": record.exit_reason,
                    "rejection_reason": record.rejection_reason,
                } for record in records
            ],
            "runner_errors": errors,
            "fundamental_preflight": external_snapshot,
            "ai_preflight": ai_preflight,
            "latest_ai_analysis": journal.get_state("ai_latest_analysis", {}),
            "log_file": str(log_path),
            "event_log": str(events_path),
        }
        report_path.write_text(json.dumps(report, indent=2, default=json_default), encoding="utf-8")
        write_jsonl(events_path, {"event": "session_finished", "at": utc_now().isoformat(), "report": report})
        LOG.info("Trader session stopped. cycles=%d trades=%d closed=%d realized_session_pnl=%.2f equity_change=%.2f",
                 cycles, len(records), len(closed_records), realized_pnl, report["equity_change_usd"])
        LOG.info("Report: %s", report_path)
        return 0

    finally:
        stop_sleep_inhibitor(sleep_inhibitor)
        stop_refresh.set()
        if refresh_task and not refresh_task.done():
            refresh_task.cancel()
            try:
                await refresh_task
            except asyncio.CancelledError:
                pass
        runner.status.running = False
        try:
            current_session = journal.get_state("ai_session_status", {})
            if isinstance(current_session, dict) and current_session.get("active"):
                current_session.update({
                    "active": False,
                    "finished_at": utc_now().isoformat(),
                    "last_status": "Session finished or halted",
                })
                journal.set_state("ai_session_status", current_session)
                record_activity(journal, {
                    "category": "SYSTEM",
                    "title": "Autonomous XAUUSD AI demo session stopped",
                    "message": "The session runner has stopped. Review the final report and MT5 positions.",
                    "status": "stopped",
                })
        except Exception:
            LOG.exception("Could not persist final AI session status")
        try:
            if await broker.is_connected():
                await broker.disconnect()
        except Exception:
            pass
        lock_handle.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Run the XAUUSD Groq AI demo trader until stopped (or an optional time limit)."
    )
    parser.add_argument(
        "--hours", type=float, default=0.0,
        help="Optional automatic stop after this many hours. Default 0 means run indefinitely until stopped.",
    )
    parser.add_argument("--poll-seconds", type=float, default=10.0)
    parser.add_argument(
        "--preflight-only",
        action="store_true",
        help="Verify MT5, market data and the selected Groq account without starting the trader or submitting orders.",
    )
    args = parser.parse_args()
    if args.hours < 0 or args.hours > 168:
        raise SystemExit("--hours must be 0 (indefinite) or between 0 and 168.")
    if not (1.0 <= args.poll_seconds <= 60.0):
        raise SystemExit("--poll-seconds must be between 1 and 60.")
    if args.preflight_only and args.hours != 0:
        raise SystemExit("--preflight-only cannot be combined with --hours.")
    raise SystemExit(asyncio.run(main(args.hours, args.poll_seconds, args.preflight_only)))
