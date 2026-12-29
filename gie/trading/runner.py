"""Persistent dashboard-managed autonomous trader dedicated to XAUUSD.

Runs continuously until the account owner stops it or a hard safety gate halts
it. Every entry remains subject to deterministic risk and demo-only controls.
Stopping automation never sends a market close merely because the process stops.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import apply_autonomous_demo_profile, get_settings
from .broker import Broker, BrokerError, create_broker
from .decision import DecisionEngine
from .execution import ExecutionEngine
from .news_guard import sync_official_economic_calendar
from .radar_execution import build_strategy_radar_proposal
from .journal import TradeJournal
from .ai_analyst import record_activity
from .types import SetupType, TradeDirection, TradeStatus

log = logging.getLogger(__name__)


def _autonomous_demo_enabled() -> bool:
    return os.getenv("BULLIONYX_ENABLE_AUTONOMOUS_DEMO", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }


@dataclass
class RunnerStatus:
    running: bool = False
    broker_connected: bool = False
    mode: str = "both"
    symbol: str = "XAUUSD"
    symbols: list[str] = field(default_factory=lambda: ["XAUUSD"])
    active_symbol: str | None = None
    auto_execute: bool = False
    cycles_completed: int = 0
    trades_executed: int = 0
    trades_rejected: int = 0
    consecutive_errors: int = 0
    started_at: str | None = None
    last_cycle_at: str | None = None
    last_error: str | None = None
    last_signals: dict[str, dict[str, Any]] = field(default_factory=dict)
    strategy_brain: dict[str, Any] = field(default_factory=dict)
    scan_interval_seconds: float = 1.0
    max_concurrent_positions: int | None = None
    active_xauusd_positions: int = 0
    actual_scan_interval_seconds: float | None = None
    last_scan_duration_seconds: float | None = None
    radar_scan_count: int = 0
    actual_cycle_interval_seconds: float | None = None
    last_cycle_duration_seconds: float | None = None
    market_data_ready: bool = False
    waiting_for_market_data: bool = False
    market_data_wait_reason: str | None = None
    market_spread_points: float | None = None
    spread_entry_blocked: bool = False
    spread_block_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "broker_connected": self.broker_connected,
            "mode": self.mode,
            "symbol": self.symbol,
            "symbols": self.symbols,
            "active_symbol": self.active_symbol,
            "auto_execute": self.auto_execute,
            "cycles_completed": self.cycles_completed,
            "trades_executed": self.trades_executed,
            "trades_rejected": self.trades_rejected,
            "consecutive_errors": self.consecutive_errors,
            "started_at": self.started_at,
            "last_cycle_at": self.last_cycle_at,
            "last_error": self.last_error,
            "market_data_ready": self.market_data_ready,
            "waiting_for_market_data": self.waiting_for_market_data,
            "market_data_wait_reason": self.market_data_wait_reason,
            "market_spread_points": self.market_spread_points,
            "spread_entry_blocked": self.spread_entry_blocked,
            "spread_block_reason": self.spread_block_reason,
            "last_signals": self.last_signals,
            "strategy_brain": self.strategy_brain,
            "scan_interval_seconds": self.scan_interval_seconds,
            "max_concurrent_positions": self.max_concurrent_positions,
            "active_xauusd_positions": self.active_xauusd_positions,
            "actual_scan_interval_seconds": self.actual_scan_interval_seconds,
            "last_scan_duration_seconds": self.last_scan_duration_seconds,
            "radar_scan_count": self.radar_scan_count,
            "actual_cycle_interval_seconds": self.actual_cycle_interval_seconds,
            "last_cycle_duration_seconds": self.last_cycle_duration_seconds,
        }


class AutonomousTrader:
    """Runs continuous multi-pair SETUP and/or SCALP analysis and risk-checked execution."""

    def __init__(
        self,
        broker: Broker | None = None,
        journal: TradeJournal | None = None,
        mode: str | None = None,
        symbol: str | None = None,
        symbols: list[str] | None = None,
        poll_seconds: float | None = None,
        auto_execute: bool = False,
        settings=None,
    ):
        self.settings = settings or get_settings()
        # Apply the deterministic Strategy Brain execution profile only to unattended MT5 demo.
        # Live execution remains blocked independently below.
        if auto_execute and self.settings.broker_type == "mt5_demo":
            apply_autonomous_demo_profile(self.settings)
        if auto_execute and self.settings.broker_type not in {"mock", "mt5_demo"}:
            raise BrokerError("Autonomous execution is disabled for live and non-MT5 broker adapters.")
        if auto_execute and self.settings.broker_type == "mt5_demo":
            if not _autonomous_demo_enabled():
                raise BrokerError(
                    "Autonomous execution is disabled for MT5 demo until BULLIONYX_ENABLE_AUTONOMOUS_DEMO=true "
                    "after verifying the configured demo account."
                )
            if self.settings.allow_live_trading:
                raise BrokerError(
                    "Unsafe autonomy configuration: ALLOW_LIVE_TRADING must remain false."
                )
        requested_symbols = (
            [s.strip() for s in symbols if s and s.strip()]
            if symbols else
            ([symbol.strip()] if symbol and symbol.strip() else ["XAUUSD"])
        )
        if any(item.upper() != "XAUUSD" for item in requested_symbols):
            raise BrokerError("BULLIONYX is XAUUSD-only; other trading symbols are blocked.")
        self.symbols = ["XAUUSD"]
        self.symbol = self.symbols[0]
        self.mode = (mode or self.settings.trade_mode or "both").lower()
        configured_poll_seconds = float(
            poll_seconds if poll_seconds is not None else self.settings.autonomous_poll_seconds
        )
        # Deterministic Strategy Brain mode checks the live broker every second.
        # Signals still require fresh completed-bar TRIGGERED candidates.
        self.poll_seconds = (
            1.0
            if (
                auto_execute
                and self.settings.broker_type == "mt5_demo"
                and getattr(self.settings, "autonomous_strategy_radar_execution", False)
            )
            else max(0.1, configured_poll_seconds)
        )
        self.broker = broker or create_broker(symbol=self.symbol)
        self.journal = journal or TradeJournal()
        self.decision = DecisionEngine(broker=self.broker, journal=self.journal, settings=self.settings)
        self.execution = ExecutionEngine(broker=self.broker, journal=self.journal, settings=self.settings)
        self.auto_execute = bool(auto_execute)
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._last_eval: dict[tuple[str, SetupType], datetime] = {}
        self._pair_cursor: int = 0
        self._brain_candles: dict[str, list[Any]] = {}
        self._brain_last_bucket: dict[str, int] = {}
        self._brain_last_fetch_at: dict[str, datetime] = {}
        self._last_brain_scan_started_monotonic: float | None = None
        self._radar_scanner_active = False
        self._radar_scan_task: asyncio.Task | None = None
        self._session_lock_handle = None
        self.status = RunnerStatus(
            mode=self.mode,
            symbol=self.symbol,
            symbols=list(self.symbols),
            auto_execute=self.auto_execute,
            scan_interval_seconds=self.poll_seconds,
            max_concurrent_positions=self._configured_position_capacity(),
        )

    def _configured_position_capacity(self) -> int | None:
        """Return the tightest positive position-count limit; zero means unlimited."""
        limits = (
            max(0, int(self.settings.max_simultaneous_positions)),
            max(0, int(getattr(self.settings, "max_positions_per_symbol", 1))),
        )
        finite_limits = [limit for limit in limits if limit > 0]
        return min(finite_limits) if finite_limits else None

    def acquire_session_lock(self) -> bool:
        """Acquire the machine-wide autonomous XAUUSD session lock."""
        if self._session_lock_handle is not None:
            return True
        lock_path = self.settings.data_dir / "overnight" / "xauusd_ai_session.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return False
        self._session_lock_handle = handle
        return True

    def release_session_lock(self) -> None:
        handle = self._session_lock_handle
        self._session_lock_handle = None
        if handle is None:
            return
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def _active_types(self) -> list[SetupType]:
        # The AI analyst makes one unified decision per review cycle and selects
        # the resulting setup/timeframe itself. Do not run parallel fixed-rule
        # scalp + setup filters against the same market snapshot.
        if self.settings.ai_trader_enabled:
            return [SetupType.SETUP]
        if self.mode == "setup":
            return [SetupType.SETUP]
        if self.mode == "scalp":
            return [SetupType.SCALP]
        return [SetupType.SCALP, SetupType.SETUP]

    def _cooldown_ready(self, symbol: str, setup_type: SetupType, now: datetime) -> bool:
        last = self._last_eval.get((symbol, setup_type))
        if last is None:
            return True
        cooldown = (
            self.settings.ai_min_review_interval_seconds
            if self.settings.ai_trader_enabled
            else self.settings.scalp_cooldown_seconds
            if setup_type == SetupType.SCALP
            else self.settings.setup_cooldown_seconds
        )
        return (now - last).total_seconds() >= cooldown

    def _strategy_brain_priority(self, now: datetime) -> tuple[bool, list[str]]:
        """Return whether a new unreviewed strategy trigger should bypass normal scan cooldown."""
        brain = self.journal.get_state("xau_strategy_brain_state", {})
        monitor = self.journal.get_state("ai_entry_review_monitor", {})
        candidates = brain.get("candidates", []) if isinstance(brain, dict) else []
        reviewed = set(monitor.get("strategy_event_keys", [])) if isinstance(monitor, dict) else set()
        fresh_keys: list[str] = []
        try:
            from .strategy_brain import SECONDS, SIGNAL_MAX_AGE_SECONDS
            for item in candidates:
                if not isinstance(item, dict) or item.get("state") != "TRIGGERED":
                    continue
                key = str(item.get("event_key") or "")
                if not key or key in reviewed:
                    continue
                source_at = datetime.fromisoformat(str(item.get("source_bar_at", "")).replace("Z", "+00:00"))
                if source_at.tzinfo is None:
                    source_at = source_at.replace(tzinfo=timezone.utc)
                timeframe = str(item.get("timeframe") or "M15")
                ttl = SIGNAL_MAX_AGE_SECONDS.get(
                    timeframe, 2 * SECONDS.get(timeframe, 900)
                )
                if (now - source_at.astimezone(timezone.utc)).total_seconds() <= ttl:
                    fresh_keys.append(key)
        except Exception as exc:
            log.warning("Could not determine strategy-brain priority events: %s", exc)
            return False, []

        if not fresh_keys:
            return False, []
        last_attempt = self.journal.get_state("xau_strategy_brain_review_attempt", {})
        if isinstance(last_attempt, dict):
            attempted_at = last_attempt.get("at")
            try:
                attempted = datetime.fromisoformat(str(attempted_at).replace("Z", "+00:00"))
                if attempted.tzinfo is None:
                    attempted = attempted.replace(tzinfo=timezone.utc)
                if (now - attempted.astimezone(timezone.utc)).total_seconds() < 60.0:
                    return False, fresh_keys
            except (TypeError, ValueError):
                pass
        return True, sorted(set(fresh_keys))

    async def _market_data_wait_reason(self) -> str | None:
        """Check whether XAUUSD quote and M1 data are fresh enough to manage positions.

        A wide spread blocks new entries but does not make a fresh quote stale.
        Position monitoring therefore continues when quote/M1 data are fresh;
        entry spread limits are enforced separately before entry submission
        and again inside ExecutionEngine.
        """
        if not (self.auto_execute and self.settings.broker_type == "mt5_demo"):
            self.status.market_data_ready = True
            self.status.waiting_for_market_data = False
            self.status.market_data_wait_reason = None
            self.status.market_spread_points = None
            self.status.spread_entry_blocked = False
            self.status.spread_block_reason = None
            return None

        reason = None
        spread_points = None
        spread_reason = None
        now = datetime.now(timezone.utc)
        try:
            quote = await self.broker.get_price("XAUUSD")
            quote_time = quote.timestamp
            if quote_time.tzinfo is None:
                quote_time = quote_time.replace(tzinfo=timezone.utc)
            quote_age = (now - quote_time).total_seconds()
            maximum_quote_age = float(self.settings.max_tick_age_seconds)
            if quote_age < -5.0:
                reason = f"XAUUSD quote timestamp is {-quote_age:.1f}s in the future."
            elif quote_age > maximum_quote_age:
                reason = (
                    f"XAUUSD quote is stale ({quote_age:.1f}s old; "
                    f"maximum {maximum_quote_age:.1f}s)."
                )
            else:
                spread_points = float(quote.spread_points)
                maximum_spread = float(self.settings.max_spread_points)
                if spread_points > maximum_spread:
                    spread_reason = (
                        f"XAUUSD spread is {spread_points:.1f} points; "
                        f"maximum permitted is {maximum_spread:.1f}."
                    )
        except Exception as exc:
            reason = f"Fresh XAUUSD quote unavailable: {type(exc).__name__}: {exc}"

        if reason is None:
            try:
                m1_bars = await self.broker.get_candles("XAUUSD", "M1", count=2)
                if not m1_bars:
                    reason = "Fresh XAUUSD M1 candles are unavailable."
                else:
                    latest_bar_time = m1_bars[-1].timestamp
                    if latest_bar_time.tzinfo is None:
                        latest_bar_time = latest_bar_time.replace(tzinfo=timezone.utc)
                    bar_age = (now - latest_bar_time).total_seconds()
                    maximum_bar_age = 60.0 + float(self.settings.max_tick_age_seconds)
                    if bar_age < -5.0:
                        reason = f"XAUUSD M1 candle timestamp is {-bar_age:.1f}s in the future."
                    elif bar_age > maximum_bar_age:
                        reason = (
                            f"XAUUSD M1 candles are stale ({bar_age:.1f}s old; "
                            f"maximum {maximum_bar_age:.1f}s)."
                        )
            except Exception as exc:
                reason = f"Fresh XAUUSD M1 data unavailable: {type(exc).__name__}: {exc}"

        previous_wait_reason = self.status.market_data_wait_reason
        self.status.market_data_ready = reason is None
        self.status.waiting_for_market_data = reason is not None
        self.status.market_data_wait_reason = reason
        self.status.market_spread_points = spread_points
        self.status.spread_entry_blocked = spread_reason is not None and reason is None
        self.status.spread_block_reason = spread_reason if reason is None else None
        if reason:
            self.status.last_error = reason
        elif previous_wait_reason and self.status.last_error == previous_wait_reason:
            self.status.last_error = None
        return reason

    async def _scan_strategy_brain(self) -> dict[str, Any] | None:
        """Poll each XAUUSD timeframe at its bar boundary and persist radar states."""
        if (
            self.auto_execute
            and self.settings.broker_type == "mt5_demo"
            and self.status.waiting_for_market_data
        ):
            return {
                "status": "waiting_for_market_data",
                "reason": self.status.market_data_wait_reason,
            }
        from .strategy_brain import SECONDS, scan_strategy_brain, timeframe_bucket
        from .strategy_outcomes import advance_strategy_outcomes
        from .candle_intelligence import analyze_candle_market, CANDLE_STRATEGY_CATALOG

        now = datetime.now(timezone.utc)
        scan_started = asyncio.get_running_loop().time()
        previous_scan_started = getattr(self, "_last_brain_scan_started_monotonic", None)
        if previous_scan_started is not None:
            self.status.actual_scan_interval_seconds = round(
                max(0.0, scan_started - previous_scan_started), 3
            )
        self._last_brain_scan_started_monotonic = scan_started
        refresh_errors: dict[str, str] = {}
        counts = {"M5": 240, "M15": 240, "H1": 720, "H4": 240, "D1": 260}
        server_offset = float(
            getattr(self.settings, "mt5_server_utc_offset_hours", 0.0)
        )
        for timeframe, count in counts.items():
            bucket = timeframe_bucket(now, timeframe, server_offset)
            if timeframe in self._brain_candles and self._brain_last_bucket.get(timeframe) == bucket:
                continue
            try:
                rows = await self.broker.get_candles("XAUUSD", timeframe, count=count)
                if not rows:
                    raise BrokerError(f"No {timeframe} bars returned for XAUUSD.")
                self._brain_candles[timeframe] = rows
                self._brain_last_bucket[timeframe] = bucket
                self._brain_last_fetch_at[timeframe] = now
            except Exception as exc:
                refresh_errors[timeframe] = f"{type(exc).__name__}: {exc}"[:350]
                # Do not advance the bucket on failure; the next runner cycle retries.

        try:
            price = await self.broker.get_price("XAUUSD")
            spec = await self.broker.get_instrument_spec("XAUUSD")
            configured_cap = float(self.settings.max_scalp_spread_points) * float(spec.point or 0.01)
            # Keep the M5/M15 radar conservative even if a broker config is loose.
            scalp_cap = min(0.20, max(0.01, configured_cap))
            previous = self.journal.get_state("xau_strategy_brain_state", {})
            result = scan_strategy_brain(
                self._brain_candles,
                previous_state=previous if isinstance(previous, dict) else {},
                now=now,
                spread_price=float(price.spread_price),
                max_scalp_spread_price=scalp_cap,
                server_utc_offset_hours=server_offset,
                point_size=float(spec.point or spec.tick_size or 0.01),
            )

            # The book-based candle reader is a first-class companion to the
            # existing Strategy Brain catalogue. Both consume this same validated MT5
            # candle snapshot; candle candidates pass the exact same downstream
            # freshness, event-idempotency, account-risk and execution gates.
            previous_candle_state = self.journal.get_state(
                "xau_candle_intelligence_state", {}
            )
            candle_report = analyze_candle_market(
                self._brain_candles,
                previous_state=(
                    previous_candle_state if isinstance(previous_candle_state, dict) else {}
                ),
                now=now,
            )
            radar_candidates = list(result.get("candidates", []) or [])
            known_event_keys = {
                str(item.get("event_key")) for item in radar_candidates
                if isinstance(item, dict) and item.get("event_key")
            }
            for candle_candidate in candle_report.get("candidates", []):
                event_key = str(candle_candidate.get("event_key") or "")
                if event_key and event_key not in known_event_keys:
                    radar_candidates.append(candle_candidate)
                    known_event_keys.add(event_key)
            result["candidates"] = radar_candidates
            result["transitions"] = list(result.get("transitions", []) or []) + list(
                candle_report.get("transitions", []) or []
            )
            result["candle_intelligence"] = candle_report
            self.journal.set_state("xau_candle_intelligence_state", candle_report)

            evaluations = result.get("strategy_evaluations", {})
            prior_evaluation_keys = self.journal.get_state(
                "xau_strategy_brain_evaluation_keys", {}
            )
            if not isinstance(prior_evaluation_keys, dict):
                prior_evaluation_keys = {}
            new_evaluation_events: list[dict[str, Any]] = []
            for strategy_id, evaluation in (
                evaluations.items() if isinstance(evaluations, dict) else []
            ):
                if not isinstance(evaluation, dict):
                    continue
                evaluation_key = str(evaluation.get("evaluation_key") or "")
                if not evaluation_key or prior_evaluation_keys.get(strategy_id) == evaluation_key:
                    continue
                event = {
                    "evaluated_at": now.isoformat(),
                    "strategy_id": str(strategy_id),
                    "strategy": evaluation.get("strategy"),
                    "catalogue_status": evaluation.get("catalogue_status"),
                    "state": evaluation.get("state"),
                    "timeframe": evaluation.get("timeframe"),
                    "data_ready": evaluation.get("data_ready"),
                    "missing_data": evaluation.get("missing_data", {}),
                    "source_bars": evaluation.get("source_bars", {}),
                    "event_key": evaluation.get("event_key"),
                    "evaluation_key": evaluation_key,
                    "direction": evaluation.get("direction"),
                    "reason_code": evaluation.get("reason_code"),
                    "reason": evaluation.get("reason"),
                }
                new_evaluation_events.append(event)
                prior_evaluation_keys[str(strategy_id)] = evaluation_key

            evaluation_history_summary = self.journal.get_state(
                "xau_strategy_brain_evaluation_history_summary", None
            )
            # Read/rewrite the bounded history only when a strategy changes
            # state or advances to a new source bar. Stable one-second polls
            # use the cached summary and do not deserialize 1,500 journal rows.
            if new_evaluation_events or not isinstance(evaluation_history_summary, dict):
                evaluation_history = self.journal.get_state(
                    "xau_strategy_brain_evaluation_history", []
                )
                if not isinstance(evaluation_history, list):
                    evaluation_history = []
                evaluation_history.extend(new_evaluation_events)
                evaluation_history = evaluation_history[-1500:]
                evaluation_history_state_counts: dict[str, int] = {}
                evaluation_history_strategy_counts: dict[str, int] = {}
                for event in evaluation_history:
                    if not isinstance(event, dict):
                        continue
                    state_name = str(event.get("state") or "UNKNOWN")
                    strategy_name = str(event.get("strategy_id") or "unknown")
                    evaluation_history_state_counts[state_name] = (
                        evaluation_history_state_counts.get(state_name, 0) + 1
                    )
                    evaluation_history_strategy_counts[strategy_name] = (
                        evaluation_history_strategy_counts.get(strategy_name, 0) + 1
                    )
                evaluation_history_summary = {
                    "retained_events": len(evaluation_history),
                    "retention_limit": 1500,
                    "state_counts": evaluation_history_state_counts,
                    "strategy_counts": evaluation_history_strategy_counts,
                    "last_event_at": (
                        evaluation_history[-1].get("evaluated_at")
                        if evaluation_history else None
                    ),
                }
                if new_evaluation_events:
                    self.journal.set_state(
                        "xau_strategy_brain_evaluation_keys", prior_evaluation_keys
                    )
                    self.journal.set_state(
                        "xau_strategy_brain_evaluation_history", evaluation_history
                    )
                self.journal.set_state(
                    "xau_strategy_brain_evaluation_history_summary",
                    evaluation_history_summary,
                )
            result["evaluation_events"] = new_evaluation_events
            result["evaluation_history"] = evaluation_history_summary
            data_gaps = {
                sid: item.get("reason", "Strategy input data is unavailable.")
                for sid, item in evaluations.items()
                if isinstance(item, dict) and item.get("state") == "DATA_UNAVAILABLE"
            } if isinstance(evaluations, dict) else {}
            evaluation_counts: dict[str, int] = {}
            for item in evaluations.values() if isinstance(evaluations, dict) else []:
                if isinstance(item, dict):
                    key = str(item.get("state", "UNKNOWN"))
                    evaluation_counts[key] = evaluation_counts.get(key, 0) + 1
            available_bar_count = sum(
                int(item.get("closed_bars", 0))
                for item in result.get("data_coverage", {}).values()
                if isinstance(item, dict)
            )
            scan_duration = round(
                max(0.0, asyncio.get_running_loop().time() - scan_started), 3
            )
            self.status.last_scan_duration_seconds = scan_duration
            self.status.radar_scan_count += 1
            scanner_status = (
                "healthy" if not refresh_errors and not data_gaps
                else ("degraded" if available_bar_count else "unavailable")
            )
            result["scanner_health"] = {
                "status": scanner_status,
                "last_scan_at": now.isoformat(),
                "scan_duration_seconds": scan_duration,
                "actual_scan_interval_seconds": self.status.actual_scan_interval_seconds,
                "strategy_evaluation_counts": evaluation_counts,
                "strategy_data_gaps": data_gaps,
                "evaluation_events_added": len(new_evaluation_events),
                "evaluation_history": result.get("evaluation_history", {}),
                "last_quote_at": price.timestamp.isoformat(),
                "quote_age_seconds": round(max(0.0, (now - price.timestamp).total_seconds()), 2),
                "spread_price": float(price.spread_price),
                "max_scalp_spread_price": scalp_cap,
                "broker_server_utc_offset_hours": server_offset,
                "last_fetch_at": {tf: stamp.isoformat() for tf, stamp in self._brain_last_fetch_at.items()},
                "refresh_errors": refresh_errors,
                "source": "MT5 broker XAUUSD; no external quote is used for execution",
            }
            outcome_state = self.journal.get_state("xau_strategy_outcomes", {})
            outcome_state, outcome_summary = advance_strategy_outcomes(
                outcome_state if isinstance(outcome_state, dict) else {},
                result.get("candidates", []),
                bid=float(price.bid),
                ask=float(price.ask),
                now=now,
                quote_fresh=not price.is_stale(self.settings.max_tick_age_seconds),
            )
            self.journal.set_state("xau_strategy_outcomes", outcome_state)
            result["shadow_outcomes"] = {
                key: value for key, value in outcome_summary.items()
                if key != "newly_closed"
            }
            for outcome in outcome_summary.get("newly_closed", []):
                record_activity(self.journal, {
                    "category": "STRATEGY_SHADOW_OUTCOME",
                    "title": (
                        f"Shadow candidate resolved · {outcome.get('strategy_id')} "
                        f"{outcome.get('outcome', 'unknown').upper()}"
                    ),
                    "message": (
                        f"{outcome.get('direction', '').upper()} {outcome.get('timeframe')} "
                        f"candidate closed by {outcome.get('exit_reason')}; "
                        f"result={outcome.get('pnl_r')}R; MFE={outcome.get('max_favourable_r')}R; "
                        f"MAE={outcome.get('max_adverse_r')}R. Shadow result, not an executed trade."
                    ),
                    "strategy_id": outcome.get("strategy_id"),
                    "event_key": outcome.get("event_key"),
                    "pnl_r": outcome.get("pnl_r"),
                    "exit_reason": outcome.get("exit_reason"),
                    "status": "closed",
                })
            self.journal.set_state("xau_strategy_brain_state", result)
            self.journal.set_state("xau_strategy_brain_health", result["scanner_health"])
            prior_capacity_waiting = self.status.strategy_brain.get(
                "capacity_waiting", []
            )
            if not isinstance(prior_capacity_waiting, list):
                prior_capacity_waiting = []
            self.status.strategy_brain = {
                "capacity_waiting": prior_capacity_waiting,
                "capacity_waiting_count": len(prior_capacity_waiting),
                "execution_mode": "deterministic_strategy_radar",
                "catalogue_size": result.get("catalogue_size", 0),
                "active_rule_count": result.get("active_rule_count", 0),
                "candle_catalogue_size": len(CANDLE_STRATEGY_CATALOG),
                "combined_catalogue_size": int(result.get("catalogue_size", 0)) + len(CANDLE_STRATEGY_CATALOG),
                "combined_active_rule_count": int(result.get("active_rule_count", 0)) + len(CANDLE_STRATEGY_CATALOG),
                "candidate_count": len(result.get("candidates", [])),
                "strategy_evaluations": evaluations,
                "strategy_evaluation_counts": evaluation_counts,
                "strategy_data_gaps": data_gaps,
                "evaluation_events": new_evaluation_events,
                "evaluation_history": result.get("evaluation_history", {}),
                "armed_count": sum(1 for item in result.get("candidates", []) if item.get("state") == "ARMED"),
                "triggered_count": sum(1 for item in result.get("candidates", []) if item.get("state") == "TRIGGERED"),
                "realized_volatility_regime": result.get("realized_volatility_regime", {}),
                "data_coverage": result.get("data_coverage", {}),
                "scanner_health": result.get("scanner_health", {}),
                "shadow_open_candidates": outcome_summary.get("open_candidates", 0),
                "shadow_closed_candidates": outcome_summary.get("closed_candidates", 0),
                "shadow_tracking_paused": outcome_summary.get("tracking_paused_for_stale_quote", False),
                "candle_intelligence": result.get("candle_intelligence", {}),
                "candle_candidate_count": len(
                    result.get("candle_intelligence", {}).get("candidates", [])
                ),
                "candle_new_candidate_count": result.get(
                    "candle_intelligence", {}
                ).get("new_candidate_count", 0),
                "candle_pattern_evaluations": result.get(
                    "candle_intelligence", {}
                ).get("pattern_evaluations", []),
                "candle_pattern_evaluation_counts": result.get(
                    "candle_intelligence", {}
                ).get("pattern_evaluation_counts", {}),
                "candle_pattern_rejection_counts": result.get(
                    "candle_intelligence", {}
                ).get("pattern_rejection_counts", {}),
                "candle_level_watches": result.get(
                    "candle_intelligence", {}
                ).get("level_watches", []),
                "orders_submitted": False,
            }

            for transition in result.get("transitions", []):
                transition_name = str(transition.get("transition", ""))
                if not (transition_name.endswith("->TRIGGERED") or transition_name.endswith("->ARMED")):
                    continue
                stage = str(transition.get("state", "TRIGGERED"))
                record_activity(self.journal, {
                    "category": "STRATEGY_RADAR",
                    "title": (
                        f"{stage} {transition.get('direction', 'unknown').upper()} watch · "
                        f"{transition.get('strategy_id')} {transition.get('strategy')}"
                    ),
                    "message": (
                        f"Completed {transition.get('timeframe')} bar at "
                        f"{transition.get('source_bar_at')}; reference entry="
                        f"{transition.get('reference_entry')}, stop={transition.get('reference_stop')}, "
                        f"target={transition.get('reference_target')}, reference R:R="
                        f"{transition.get('reference_risk_reward')}. "
                        f"{transition.get('rationale')} This is a radar candidate, not an order."
                    ),
                    "strategy_id": transition.get("strategy_id"),
                    "direction": transition.get("direction"),
                    "timeframe": transition.get("timeframe"),
                    "source_bar_at": transition.get("source_bar_at"),
                    "reference_entry": transition.get("reference_entry"),
                    "reference_stop": transition.get("reference_stop"),
                    "reference_target": transition.get("reference_target"),
                    "status": stage.lower(),
                })
            return result
        except Exception as exc:
            self.status.last_scan_duration_seconds = round(
                max(0.0, asyncio.get_running_loop().time() - scan_started), 3
            )
            log.warning("XAUUSD strategy brain scan failed: %s", exc, exc_info=True)
            health = {
                "status": "unavailable",
                "last_scan_at": now.isoformat(),
                "scan_duration_seconds": self.status.last_scan_duration_seconds,
                "actual_scan_interval_seconds": self.status.actual_scan_interval_seconds,
                "refresh_errors": refresh_errors,
                "error": f"{type(exc).__name__}: {exc}"[:500],
            }
            self.journal.set_state("xau_strategy_brain_health", health)
            self.status.strategy_brain = {"scanner_health": health, "orders_submitted": False}
            return None

    async def _strategy_radar_poll_loop(self) -> None:
        """Keep XAUUSD radar polling on its own one-second cadence."""
        target_interval = max(0.1, float(self.poll_seconds))
        loop = asyncio.get_running_loop()
        while not self._stop_event.is_set():
            started = loop.time()
            try:
                await self._scan_strategy_brain()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("Independent XAUUSD radar poll failed: %s", exc)
            remaining = max(0.0, target_interval - (loop.time() - started))
            if remaining <= 0:
                continue
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                pass

    async def _review_ai_positions(
        self,
        positions: list[Any],
        cycle_summary: dict[str, Any] | None = None,
    ) -> None:
        """Review session-owned XAUUSD positions without blocking daily-risk protection."""
        if not self.settings.ai_trader_enabled or not self.auto_execute:
            return
        tracked_ids = set(self.journal.get_state("ai_session_trade_ids", []) or [])
        if not tracked_ids:
            return
        for position in positions:
            if not str(position.symbol).upper().replace("/", "").startswith("XAUUSD"):
                continue
            try:
                record = await self.journal.find_by_position(str(position.ticket))
                if (
                    not record
                    or record.status != TradeStatus.OPEN
                    or record.trade_id not in tracked_ids
                    or not str(record.symbol).upper().replace("/", "").startswith("XAUUSD")
                ):
                    continue

                review = await self.decision.review_open_position(position, record)
                if cycle_summary is not None and review.get("action") != "not_due":
                    cycle_summary.setdefault("position_reviews", []).append({
                        "ticket": str(position.ticket),
                        "trade_id": record.trade_id,
                        "action": review.get("action"),
                        "confidence": review.get("confidence"),
                        "thesis_invalidated": review.get("thesis_invalidated"),
                        "reason": review.get("reason"),
                        "execution_eligible": review.get("execution_eligible", False),
                    })

                if review.get("action") != "close" or review.get("execution_eligible") is not True:
                    continue

                closed_record = await self.execution.close_position(
                    record.trade_id,
                    reason="ai_thesis_invalidated",
                )
                if closed_record and closed_record.status == TradeStatus.CLOSED:
                    if cycle_summary is not None:
                        cycle_summary.setdefault("closed_or_updated", []).append(closed_record.trade_id)
                    record_activity(self.journal, {
                        "category": "AI_EXIT_EXECUTED",
                        "title": "AI-directed XAUUSD exit confirmed",
                        "message": (
                            f"Position {position.ticket} closed after a structured AI review. "
                            f"Reason={review.get('reason')}; exit trigger={review.get('exit_trigger')}; "
                            f"confidence={float(review.get('confidence') or 0):.2f}; "
                            f"realised P/L={closed_record.pnl_usd}."
                        ),
                        "trade_id": closed_record.trade_id,
                        "ticket": str(position.ticket),
                        "pnl_usd": closed_record.pnl_usd,
                        "exit_price": closed_record.close_price,
                        "status": "closed",
                    })
                else:
                    record_activity(self.journal, {
                        "category": "AI_EXIT_NOT_CONFIRMED",
                        "title": "AI close recommendation was not confirmed by MT5",
                        "message": (
                            f"Position {position.ticket} was not confirmed closed. "
                            "The existing broker-side SL/TP remain the fallback; inspect MT5."
                        ),
                        "trade_id": record.trade_id,
                        "ticket": str(position.ticket),
                        "status": "warning",
                    })
            except Exception as review_exc:
                log.warning(
                    "AI position review failed for XAUUSD ticket=%s: %s",
                    position.ticket,
                    review_exc,
                    exc_info=True,
                )
                record_activity(self.journal, {
                    "category": "DATA_WARNING",
                    "title": f"AI position review failed · XAUUSD {position.ticket}",
                    "message": f"{type(review_exc).__name__}: {review_exc}. Broker-side SL/TP/trailing management remains active.",
                    "status": "warning",
                })

    @staticmethod
    def _is_retryable_mt5_sync_rejection(reason: str | None) -> bool:
        """Identify sync-health rejections that did not submit a broker order."""
        text = str(reason or "").casefold()
        return any(marker in text for marker in (
            "mt5 history reconciliation is degraded",
            "mt5 history sync has not completed",
            "mt5 history sync is stale",
            "mt5 history sync timestamp is invalid",
        ))

    @staticmethod
    def _is_retryable_market_execution_rejection(reason: str | None) -> bool:
        """Retry a fresh radar event only when the adapter confirms no order was executed."""
        text = str(reason or "").casefold()
        return any(marker in text for marker in (
            "slippage ",
            "final mt5 spread",
            "spread points exceeds",
            "quote is stale",
            "tick is stale",
            "tick timestamp is",
            "fresh xauusd quote unavailable",
            "order_send was not called",
            "no order was sent",
        ))

    async def _execute_strategy_radar_candidates(
        self,
        account,
        daily_loss_usd: float,
        now: datetime,
        cycle_summary: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute every fresh, distinct Strategy Brain trigger allowed by live account and broker constraints."""
        from .strategy_brain import CATALOG_BY_ID, SECONDS, SIGNAL_MAX_AGE_SECONDS
        from .candle_intelligence import CANDLE_STRATEGY_CATALOG

        catalogue = {**CATALOG_BY_ID, **CANDLE_STRATEGY_CATALOG}

        max_total_positions = max(0, int(self.settings.max_simultaneous_positions))
        max_symbol_positions = max(
            0, int(getattr(self.settings, "max_positions_per_symbol", 1))
        )
        finite_capacity_limits = [
            limit for limit in (max_total_positions, max_symbol_positions) if limit > 0
        ]
        capacity = min(finite_capacity_limits) if finite_capacity_limits else None
        result: dict[str, Any] = {
            "mode": "deterministic_strategy_radar",
            "status": "waiting_for_triggered_candidate",
            "orders_submitted": False,
            "opened_count": 0,
            "groq_required": False,
            "scan_interval_seconds": self.poll_seconds,
            "max_concurrent_positions": capacity,
            "executions": [],
            "capacity_waiting": [],
        }
        self.status.strategy_brain["capacity_waiting"] = []
        self.status.strategy_brain["capacity_waiting_count"] = 0
        self.status.strategy_brain["execution_mode"] = "deterministic_strategy_radar"
        initial_positions = await self.broker.get_positions("XAUUSD")
        self.status.active_xauusd_positions = len(initial_positions)
        result["open_positions_before_scan"] = len(initial_positions)

        brain = self.journal.get_state("xau_strategy_brain_state", {})
        if not isinstance(brain, dict):
            result["status"] = "strategy_brain_state_unavailable"
            return result

        health = brain.get("scanner_health", {})
        if not isinstance(health, dict) or health.get("status") not in {"healthy", "degraded"}:
            result["status"] = "scanner_unavailable"
            result["reason"] = "MT5 strategy scanner is not healthy."
            return result
        try:
            scan_at = datetime.fromisoformat(
                str(health.get("last_scan_at", "")).replace("Z", "+00:00")
            )
            if scan_at.tzinfo is None:
                scan_at = scan_at.replace(tzinfo=timezone.utc)
            scan_age = (now - scan_at.astimezone(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            result["status"] = "scanner_timestamp_invalid"
            return result
        if scan_age < -10 or scan_age > max(180.0, self.poll_seconds * 6.0):
            result["status"] = "scanner_snapshot_stale"
            result["reason"] = f"Last Strategy Brain scan is {scan_age:.1f}s old."
            return result

        coverage = brain.get("data_coverage", {})
        last_fetch = health.get("last_fetch_at", {})
        candidates = brain.get("candidates", [])
        if not isinstance(candidates, list):
            candidates = []

        state_key = self.journal.account_state_key(
            "xau_strategy_brain_execution_events", account
        )
        event_history = self.journal.get_state(state_key, {})
        if not isinstance(event_history, dict):
            event_history = {}

        eligible: list[tuple[float, dict[str, Any], str]] = []
        seen_event_keys: set[str] = set()
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            if str(candidate.get("state", "")).upper() != "TRIGGERED":
                continue
            strategy_id = str(candidate.get("strategy_id", "")).upper()
            definition = catalogue.get(strategy_id)
            if not definition or definition.get("status") != "active":
                continue
            timeframe = str(candidate.get("timeframe", "")).upper()
            if timeframe not in SECONDS:
                continue
            # A candidate must use the timeframe assigned to its active
            # catalogue strategy; arbitrary strategy/timeframe combinations
            # are not eligible for execution.
            if timeframe != str(definition.get("tf", "")).upper():
                continue
            evaluations = brain.get("strategy_evaluations", {})
            strategy_evaluation = (
                evaluations.get(strategy_id) if isinstance(evaluations, dict) else None
            )
            if isinstance(strategy_evaluation, dict):
                if strategy_evaluation.get("data_ready") is not True:
                    continue
            else:
                # Compatibility with older persisted radar states and test fixtures.
                tf_coverage = coverage.get(timeframe, {}) if isinstance(coverage, dict) else {}
                if not isinstance(tf_coverage, dict) or not tf_coverage.get("ready"):
                    continue
            fetched_at = last_fetch.get(timeframe) if isinstance(last_fetch, dict) else None
            try:
                fetched_stamp = datetime.fromisoformat(str(fetched_at).replace("Z", "+00:00"))
                if fetched_stamp.tzinfo is None:
                    fetched_stamp = fetched_stamp.replace(tzinfo=timezone.utc)
                fetched_age = (now - fetched_stamp.astimezone(timezone.utc)).total_seconds()
            except (TypeError, ValueError):
                continue
            if fetched_age < -10 or fetched_age > (2 * SECONDS[timeframe] + 90):
                continue
            try:
                source_at = datetime.fromisoformat(
                    str(candidate.get("source_bar_at", "")).replace("Z", "+00:00")
                )
                if source_at.tzinfo is None:
                    source_at = source_at.replace(tzinfo=timezone.utc)
                age = (now - source_at.astimezone(timezone.utc)).total_seconds()
            except (TypeError, ValueError):
                continue
            ttl = SIGNAL_MAX_AGE_SECONDS.get(timeframe, 2 * SECONDS[timeframe])
            if age < -30 or age > ttl:
                continue

            event_key = str(candidate.get("event_key") or "").strip()
            if not event_key:
                event_key = "|".join((
                    strategy_id,
                    str(candidate.get("direction", "")).lower(),
                    timeframe,
                    str(candidate.get("source_bar_at", "")),
                    "TRIGGERED",
                ))
            if not event_key or event_key in seen_event_keys:
                continue
            seen_event_keys.add(event_key)

            # A confirmed no-send market/sync rejection may be retried only
            # while the original completed-bar event remains fresh. Any
            # started/uncertain broker submission remains permanently locked.
            previous_attempt = event_history.get(event_key)
            if previous_attempt is not None:
                if not isinstance(previous_attempt, dict):
                    continue
                previous_status = str(previous_attempt.get("status", ""))
                previous_reason = str(previous_attempt.get("rejection_reason") or "")
                prior_transient_block = (
                    previous_status in {
                        "waiting_for_market_reprice",
                        "waiting_for_mt5_history_sync",
                        "waiting_for_position_capacity",
                    }
                    or (
                        previous_status == "rejected_risk"
                        and (
                            self._is_retryable_mt5_sync_rejection(previous_reason)
                            or self._is_retryable_market_execution_rejection(previous_reason)
                        )
                    )
                )
                if not prior_transient_block:
                    continue
                retry_after = previous_attempt.get("retry_after_at")
                if retry_after:
                    try:
                        retry_stamp = datetime.fromisoformat(
                            str(retry_after).replace("Z", "+00:00")
                        )
                        if retry_stamp.tzinfo is None:
                            retry_stamp = retry_stamp.replace(tzinfo=timezone.utc)
                        if now < retry_stamp.astimezone(timezone.utc):
                            continue
                    except (TypeError, ValueError):
                        continue
                elif previous_attempt.get("attempted_at"):
                    try:
                        attempted = datetime.fromisoformat(
                            str(previous_attempt["attempted_at"]).replace("Z", "+00:00")
                        )
                        if attempted.tzinfo is None:
                            attempted = attempted.replace(tzinfo=timezone.utc)
                        if (now - attempted.astimezone(timezone.utc)).total_seconds() < 60.0:
                            continue
                    except (TypeError, ValueError):
                        continue

            ranking = candidate.get("performance_evidence", {})
            try:
                score = (
                    float(
                        ranking.get("ranking_score", candidate.get("ranking_score", 50.0))
                    ) if isinstance(ranking, dict) else float(candidate.get("ranking_score", 50.0))
                )
            except (TypeError, ValueError):
                score = 50.0
            if not math.isfinite(score):
                score = 50.0
            eligible.append((score, candidate, event_key))

        if not eligible:
            result["status"] = "no_fresh_unattempted_trigger"
            return result

        eligible.sort(key=lambda item: item[0], reverse=True)
        spec = await self.broker.get_instrument_spec("XAUUSD")
        opened: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        capacity_reached = False
        uncertain_submission = False

        for _, candidate, event_key in eligible:
            # Refresh broker exposure before every proposal. Each order is
            # sized against the latest broker account snapshot, including fills
            # and pending orders from prior candidates or manual activity.
            all_positions = await self.broker.get_positions()
            positions = [
                position for position in all_positions
                if str(position.symbol).upper().replace("/", "") == "XAUUSD"
            ]
            pending_orders = await self.broker.get_orders("XAUUSD")
            active_total = len(all_positions) + len(pending_orders)
            active_symbol = len(positions) + len(pending_orders)
            self.status.active_xauusd_positions = len(positions)

            if (
                (max_total_positions > 0 and active_total >= max_total_positions)
                or (max_symbol_positions > 0 and active_symbol >= max_symbol_positions)
            ):
                capacity_reached = True
                capacity_reason = (
                    f"XAUUSD position capacity is full: {len(positions)} open position(s), "
                    f"{len(pending_orders)} pending order(s), maximum concurrent capacity={capacity}. "
                    "The trigger remains retryable while its completed-bar source is fresh."
                )
                prior_wait = event_history.get(event_key, {})
                prior_wait = prior_wait if isinstance(prior_wait, dict) else {}
                waiting_event = {
                    "status": "waiting_for_position_capacity",
                    "attempted_at": now.isoformat(),
                    "first_wait_at": (
                        prior_wait.get("first_wait_at") or now.isoformat()
                    ),
                    "retry_after_at": (now + timedelta(seconds=1)).isoformat(),
                    "strategy_id": candidate.get("strategy_id"),
                    "event_key": event_key,
                    "open_positions": len(positions),
                    "pending_orders": len(pending_orders),
                    "capacity": capacity,
                    "rejection_reason": capacity_reason,
                }
                event_history[event_key] = waiting_event
                self.journal.set_state(
                    state_key, dict(list(event_history.items())[-200:])
                )
                wait_summary = {
                    "strategy_id": candidate.get("strategy_id"),
                    "event_key": event_key,
                    "open_positions": len(positions),
                    "pending_orders": len(pending_orders),
                    "capacity": capacity,
                    "retry_after_at": waiting_event["retry_after_at"],
                    "reason": capacity_reason,
                }
                result["capacity_waiting"].append(wait_summary)
                cycle_summary.setdefault("capacity_waiting", []).append(wait_summary)
                self.status.strategy_brain["capacity_waiting"].append(wait_summary)
                self.status.strategy_brain["capacity_waiting_count"] = len(
                    self.status.strategy_brain["capacity_waiting"]
                )
                if prior_wait.get("status") != "waiting_for_position_capacity":
                    record_activity(self.journal, {
                        "category": "STRATEGY_CAPACITY_WAIT",
                        "title": (
                            f"Strategy trigger waiting for position capacity · "
                            f"{candidate.get('strategy_id')}"
                        ),
                        "message": capacity_reason,
                        "strategy_id": candidate.get("strategy_id"),
                        "event_key": event_key,
                        "open_positions": len(positions),
                        "pending_orders": len(pending_orders),
                        "capacity": capacity,
                        "status": "waiting",
                    })
                continue

            quote = await self.broker.get_price("XAUUSD")
            account = await self.broker.get_account()
            proposal, rejection = build_strategy_radar_proposal(
                candidate=candidate,
                account=account,
                spec=spec,
                price=quote,
                settings=self.settings,
                now=now,
            )
            if proposal is None:
                event_history[event_key] = {
                    "status": "not_executable",
                    "attempted_at": now.isoformat(),
                    "strategy_id": candidate.get("strategy_id"),
                    "reason": rejection,
                }
                self.journal.set_state(
                    state_key, dict(list(event_history.items())[-200:])
                )
                rejected.append({
                    "event_key": event_key,
                    "strategy_id": candidate.get("strategy_id"),
                    "reason": rejection,
                })
                record_activity(self.journal, {
                    "category": "EXECUTION_BLOCKED",
                    "title": f"Strategy trigger not executable · {candidate.get('strategy_id')}",
                    "message": str(rejection or "Deterministic proposal validation failed."),
                    "strategy_id": candidate.get("strategy_id"),
                    "event_key": event_key,
                    "status": "rejected",
                })
                continue

            proposal.status = TradeStatus.APPROVED
            proposal.approved_by = "autonomous_strategy_brain"
            proposal.approved_at = now
            self.journal.save_proposal(proposal)
            self.journal.set_state(
                f"autonomous_execution_authorized:{proposal.proposal_id}",
                {
                    "authorized": True,
                    "authorized_at": now.isoformat(),
                    "mode": "strategy_brain",
                    "event_key": event_key,
                },
            )
            event_history[event_key] = {
                "status": "submission_started",
                "attempted_at": now.isoformat(),
                "strategy_id": candidate.get("strategy_id"),
                "proposal_id": proposal.proposal_id,
            }
            self.journal.set_state(
                state_key, dict(list(event_history.items())[-200:])
            )

            record_activity(self.journal, {
                "category": "STRATEGY_RADAR_EXECUTION",
                "title": (
                    f"Deterministic {proposal.direction.value.upper()} candidate accepted · "
                    f"{candidate.get('strategy_id')}"
                ),
                "message": (
                    f"{candidate.get('strategy')} on {proposal.timeframe}: live entry="
                    f"{proposal.entry_price}, SL={proposal.stop_loss}, TP={proposal.take_profit}, "
                    f"target={proposal.risk_reward_ratio:.2f}R, lots={proposal.position_size_lots:.2f}, "
                    f"estimated risk={proposal.risk_amount_usd:.2f} USD. Groq was not used."
                ),
                "strategy_id": candidate.get("strategy_id"),
                "event_key": event_key,
                "proposal_id": proposal.proposal_id,
                "direction": proposal.direction.value,
                "entry": proposal.entry_price,
                "stop_loss": proposal.stop_loss,
                "take_profit": proposal.take_profit,
                "volume": proposal.position_size_lots,
                "status": "submitting",
            })

            record = await self.execution.execute_proposal(
                proposal=proposal,
                account=account,
                daily_loss_usd=daily_loss_usd,
            )
            sync_retryable = (
                record.status != TradeStatus.OPEN
                and self._is_retryable_mt5_sync_rejection(record.rejection_reason)
            )
            market_retryable = (
                record.status != TradeStatus.OPEN
                and self._is_retryable_market_execution_rejection(record.rejection_reason)
            )
            capacity_retryable = (
                record.status == TradeStatus.CANCELLED
                and "execution capacity is already reserved"
                in str(record.rejection_reason or "").casefold()
            )
            event_history[event_key] = {
                "status": (
                    "waiting_for_mt5_history_sync"
                    if sync_retryable
                    else (
                        "waiting_for_position_capacity"
                        if capacity_retryable
                        else (
                            "waiting_for_market_reprice"
                            if market_retryable
                            else ("opened" if record.status == TradeStatus.OPEN else record.status.value)
                        )
                    )
                ),
                "attempted_at": now.isoformat(),
                "retry_after_at": (
                    (now + timedelta(seconds=60)).isoformat()
                    if sync_retryable
                    else (
                        (now + timedelta(seconds=1)).isoformat()
                        if capacity_retryable
                        else ((now + timedelta(seconds=10)).isoformat() if market_retryable else None)
                    )
                ),
                "strategy_id": candidate.get("strategy_id"),
                "proposal_id": proposal.proposal_id,
                "trade_id": record.trade_id,
                "broker_order_id": record.broker_order_id,
                "rejection_reason": record.rejection_reason,
            }
            self.journal.set_state(
                state_key, dict(list(event_history.items())[-200:])
            )

            execution_summary = {
                "trade_id": record.trade_id,
                "proposal_id": proposal.proposal_id,
                "strategy_id": candidate.get("strategy_id"),
                "symbol": record.symbol,
                "direction": record.direction.value,
                "status": record.status.value,
                "entry_price": record.entry_price,
                "stop_loss": record.stop_loss,
                "take_profit": record.take_profit,
                "lots": record.position_size_lots,
                "risk_amount_usd": record.risk_amount_usd,
                "broker_order_id": record.broker_order_id,
                "rejection_reason": record.rejection_reason,
                "event_key": event_key,
            }
            cycle_summary["proposals"].append({
                "proposal_id": proposal.proposal_id,
                "symbol": proposal.symbol,
                "setup_type": proposal.setup_type.value,
                "direction": proposal.direction.value,
                "timeframe": proposal.timeframe,
                "entry_price": proposal.entry_price,
                "stop_loss": proposal.stop_loss,
                "take_profit": proposal.take_profit,
                "lots": proposal.position_size_lots,
                "confidence": None,
                "rr": proposal.risk_reward_ratio,
                "status": record.status.value,
                "reasoning": proposal.reasoning,
                "source": "strategy_brain",
                "strategy_id": candidate.get("strategy_id"),
                "event_key": event_key,
            })
            cycle_summary["executions"].append(execution_summary)
            result["executions"].append(execution_summary)

            if record.status == TradeStatus.OPEN:
                opened.append(execution_summary)
                self.status.trades_executed += 1
                tracked = self.journal.get_state("ai_session_trade_ids", [])
                if not isinstance(tracked, list):
                    tracked = []
                if record.trade_id not in tracked:
                    tracked.append(record.trade_id)
                self.journal.set_state("ai_session_trade_ids", tracked[-200:])
                record_activity(self.journal, {
                    "category": "EXECUTION",
                    "title": f"{record.direction.value.upper()} XAUUSD position OPENED",
                    "message": (
                        f"MT5 confirmed the position: order={record.broker_order_id}; "
                        f"entry={record.entry_price}; volume={record.position_size_lots}; "
                        f"SL={record.stop_loss}; TP={record.take_profit}; "
                        f"3R target; strategy={candidate.get('strategy_id')}."
                    ),
                    "trade_id": record.trade_id,
                    "strategy_id": candidate.get("strategy_id"),
                    "direction": record.direction.value,
                    "entry": record.entry_price,
                    "stop_loss": record.stop_loss,
                    "take_profit": record.take_profit,
                    "volume": record.position_size_lots,
                    "status": "open",
                })
                brain["orders_submitted"] = True
                brain["last_execution"] = execution_summary
                self.journal.set_state("xau_strategy_brain_state", brain)
                self.status.strategy_brain["orders_submitted"] = True
                self.status.strategy_brain["last_execution"] = execution_summary
            else:
                rejected.append({
                    "event_key": event_key,
                    "strategy_id": candidate.get("strategy_id"),
                    "status": record.status.value,
                    "reason": record.rejection_reason,
                })
                self.status.trades_rejected += 1
                record_activity(self.journal, {
                    "category": "EXECUTION_BLOCKED",
                    "title": "Strategy Brain order was not opened",
                    "message": str(record.rejection_reason or record.status.value),
                    "trade_id": record.trade_id,
                    "strategy_id": candidate.get("strategy_id"),
                    "event_key": event_key,
                    "status": record.status.value,
                })
                # A failed send may have an ambiguous broker outcome. Stop the
                # batch so no additional order is stacked on uncertain exposure.
                if record.status in {TradeStatus.FAILED, TradeStatus.CANCELLED}:
                    uncertain_submission = record.status == TradeStatus.FAILED
                    break

        final_positions = await self.broker.get_positions("XAUUSD")
        self.status.active_xauusd_positions = len(final_positions)
        result.update({
            "opened_count": len(opened),
            "orders_submitted": bool(opened),
            "open_positions_after_scan": len(final_positions),
            "capacity_reached": capacity_reached,
            "rejected_count": len(rejected),
            "capacity_waiting_count": len(result["capacity_waiting"]),
        })
        if opened:
            result["status"] = "multiple_opened" if len(opened) > 1 else "opened"
        elif uncertain_submission:
            result["status"] = "execution_outcome_uncertain"
        elif capacity_reached:
            result["status"] = "position_capacity_reached"
        elif rejected:
            result["status"] = "candidate_rejected"
        else:
            result["status"] = "no_fresh_unattempted_trigger"
        if rejected:
            result["rejections"] = rejected
        return result

    async def run_cycle(self) -> dict[str, Any]:
        """Run one monitoring + evaluation + optional execution cycle."""
        if self.settings.broker_type == "mt5_live":
            raise BrokerError("Autonomous runner cannot use live MT5 accounts.")
        if self.settings.broker_type == "mt5_demo" and self.auto_execute:
            if not _autonomous_demo_enabled():
                raise BrokerError("BULLIONYX_ENABLE_AUTONOMOUS_DEMO is not enabled.")
            preflight_reason = await self.execution._demo_write_block_reason()
            if preflight_reason:
                raise BrokerError(f"Autonomous demo preflight failed: {preflight_reason}")
        elif self.settings.broker_type != "mock" and self.auto_execute:
            raise BrokerError("Autonomous execution is allowed only on MT5 demo accounts.")

        if self.settings.emergency_shutdown or self.journal.get_state("emergency_shutdown", False):
            self.status.last_error = "Emergency shutdown active"
            return {"status": "halted", "reason": "emergency_shutdown"}

        if not await self.broker.is_connected():
            await self.broker.connect()
        self.status.broker_connected = await self.broker.is_connected()
        # A connected broker starts a fresh cycle; failures below are counted
        # from this point, and completed standby/risk cycles do not inherit an
        # obsolete error streak.
        self.status.consecutive_errors = 0
        self.status.last_error = None

        # Keep the runner armed through closed/paused market sessions, but do
        # not scan, manage positions or submit orders on stale XAUUSD data.
        if self.auto_execute and self.settings.broker_type == "mt5_demo":
            wait_reason = await self._market_data_wait_reason()
            if wait_reason:
                self.status.consecutive_errors = 0
                self.status.broker_connected = True
                self.status.cycles_completed += 1
                market_wait_at = datetime.now(timezone.utc)
                self.status.last_cycle_at = market_wait_at.isoformat()
                session_state = self.journal.get_state("ai_session_status", {})
                if isinstance(session_state, dict) and session_state.get("active"):
                    session_state.update({
                        "analysis_cycles": self.status.cycles_completed,
                        "last_cycle_at": market_wait_at.isoformat(),
                        "last_status": f"Waiting for fresh XAUUSD market data: {wait_reason}",
                    })
                    self.journal.set_state("ai_session_status", session_state)
                return {
                    "status": "waiting_for_market_data",
                    "symbol": "XAUUSD",
                    "reason": wait_reason,
                    "entries_enabled": False,
                }

        # The persistent runner may host a dedicated one-second radar task.
        # Direct run_cycle() callers retain the inline scan for compatibility.
        if not getattr(self, "_radar_scanner_active", False):
            await self._scan_strategy_brain()

        now = datetime.now(timezone.utc)
        cycle_summary: dict[str, Any] = {
            "timestamp": now.isoformat(),
            "symbol": self.symbol,
            "symbols": list(self.symbols),
            "mode": self.mode,
            "closed_or_updated": [],
            "proposals": [],
            "executions": [],
        }

        try:
            # Position management is a broker-write path (trailing SL, closes,
            # reconciliation). Never invoke it from a read-only dry-run.
            if self.auto_execute:
                closed = await self.execution.monitor_positions()
                cycle_summary["closed_or_updated"] = [r.trade_id for r in closed]
                for record in closed:
                    is_closed = record.status == TradeStatus.CLOSED
                    record_activity(self.journal, {
                        "category": "POSITION_CLOSED" if is_closed else "POSITION_MANAGEMENT",
                        "title": (
                            f"XAUUSD position closed · {record.direction.value.upper()}"
                            if is_closed else "XAUUSD position management update"
                        ),
                        "message": (
                            f"Trade {record.trade_id}: status={record.status.value}; "
                            f"PnL={record.pnl_usd}; exit={record.close_price}; "
                            f"reason={record.exit_reason or record.rejection_reason or 'broker management update'}."
                        ),
                        "trade_id": record.trade_id,
                        "status": record.status.value,
                        "pnl_usd": record.pnl_usd,
                        "exit_price": record.close_price,
                        "exit_reason": record.exit_reason,
                    })
            else:
                cycle_summary["position_management"] = "skipped_read_only_dry_run"

            # Review session-owned positions before evaluating the entry-risk gate.
            # This preserves AI exit decisions even while daily loss/drawdown has
            # paused new entries. Broker-side SL/TP and trailing management ran above.
            if (
                self.auto_execute
                and self.settings.ai_trader_enabled
                and not getattr(self.settings, "autonomous_strategy_radar_execution", False)
            ):
                live_positions = await self.broker.get_positions("XAUUSD")
                await self._review_ai_positions(live_positions, cycle_summary)

            # The official schedule is an advisory news-risk overlay, not an
            # entry-generation prerequisite. Chart analysis and all normal
            # broker/risk checks continue if a public calendar endpoint is down.
            # A recent successful snapshot is still enforced by ExecutionEngine
            # inside known high-impact USD release windows.
            if self.auto_execute and self.settings.broker_type == "mt5_demo":
                calendar_status = await sync_official_economic_calendar(self.journal)
                cycle_summary["news_calendar"] = calendar_status
                provider_results = calendar_status.get("provider_results")
                diagnostic = str(calendar_status.get("error") or "").strip()

                if calendar_status.get("status") != "ok":
                    advisory = (
                        "Official economic calendar is unavailable; chart-led analysis "
                        "continues without a verified scheduled-event overlay."
                    )
                    if diagnostic:
                        advisory = f"{advisory} Provider detail: {diagnostic[:400]}"
                    cycle_summary["news_calendar_advisory"] = advisory
                    cycle_summary["entry_scanning"] = "chart_based_calendar_advisory"
                    cycle_summary["news_calendar_status"] = {
                        "status": calendar_status.get("status"),
                        "last_attempt_at": calendar_status.get("last_attempt_at"),
                        "last_success_at": calendar_status.get("last_success_at"),
                        "event_count": calendar_status.get("event_count", 0),
                        "provider_results": provider_results if isinstance(provider_results, dict) else {},
                        "error": diagnostic or None,
                    }
                    self.journal.set_state("ai_news_calendar_pause", {
                        "active": False,
                        "advisory": True,
                        "reason": advisory,
                        "updated_at": now.isoformat(),
                        "provider_results": provider_results if isinstance(provider_results, dict) else {},
                        "calendar_error": diagnostic or None,
                    })
                else:
                    self.journal.set_state("ai_news_calendar_pause", {
                        "active": False,
                        "advisory": False,
                        "cleared_at": now.isoformat(),
                        "reason": None,
                    })

                if str(self.status.last_error or "").startswith("Official BLS/BEA/Federal Reserve calendar"):
                    self.status.last_error = None


            # 2. Check daily loss & drawdown gates before generating new entries
            account = await self.broker.get_account()

            # Persist the day's starting equity so restarts cannot reset the +50% target.
            # Once reached, stop opening new trades for the remainder of the UTC day;
            # existing positions remain under the normal SL/TP and position manager.
            target_pct = float(getattr(self.settings, "daily_profit_target_pct", 0.0) or 0.0)
            daily_loss_reference_equity = None
            if self.auto_execute and target_pct > 0 and account.equity > 0:
                day_key = now.astimezone(timezone.utc).date().isoformat()
                baseline_key = self.journal.account_state_key(
                    f"ai_daily_start_equity:{day_key}", account
                )
                baseline_raw = self.journal.get_state(baseline_key, None)
                try:
                    daily_start_equity = float(baseline_raw or 0.0)
                except (TypeError, ValueError):
                    daily_start_equity = 0.0
                if daily_start_equity <= 0:
                    daily_start_equity = float(account.equity)
                    self.journal.set_state(baseline_key, daily_start_equity)
                daily_loss_reference_equity = daily_start_equity

                target_equity = daily_start_equity * (1.0 + target_pct / 100.0)
                profit_target_key = self.journal.account_state_key(
                    "ai_profit_target_reached_day", account
                )
                already_reached = self.journal.get_state(profit_target_key, None) == day_key
                target_reached = already_reached or float(account.equity) >= target_equity
                cycle_summary["daily_profit_target"] = {
                    "target_pct": target_pct,
                    "starting_equity": round(daily_start_equity, 2),
                    "target_equity": round(target_equity, 2),
                    "current_equity": round(float(account.equity), 2),
                    "reached": target_reached,
                }
                if target_reached:
                    if not already_reached:
                        self.journal.set_state(profit_target_key, day_key)
                        record_activity(self.journal, {
                            "category": "RISK_CONTROL",
                            "title": "Daily profit objective reached · new entries paused",
                            "message": (
                                f"Equity reached {float(account.equity):.2f} against the "
                                f"{target_pct:.1f}% daily objective ({target_equity:.2f}). "
                                "No new entries will be opened for the rest of the UTC day; "
                                "existing positions continue to be managed."
                            ),
                            "status": "target_reached",
                        })
                    cycle_summary["entry_scanning"] = "paused_by_daily_profit_target"
                    cycle_summary["position_management"] = "still_active"
                    self.status.cycles_completed += 1
                    self.status.last_cycle_at = now.isoformat()
                    session_state = self.journal.get_state("ai_session_status", {})
                    if isinstance(session_state, dict) and session_state.get("active"):
                        session_state.update({
                            "analysis_cycles": self.status.cycles_completed,
                            "last_cycle_at": now.isoformat(),
                            "last_status": "Daily profit objective reached; position management remains active",
                        })
                        self.journal.set_state("ai_session_status", session_state)
                    return cycle_summary

            daily_loss = await self.journal.get_daily_loss_usd()
            if self.auto_execute:
                if (
                    self.settings.broker_type == "mt5_demo"
                    and getattr(self.settings, "autonomous_strategy_radar_execution", False)
                ):
                    # Autonomous demo drawdown is disabled; never let a stale
                    # historical peak become a new-entry blocker or be refreshed.
                    peak_eq = None
                else:
                    peak_eq = self.journal.update_peak_equity(account.equity, account=account)
            else:
                # Read-only dry-runs must not initialise or advance persistent risk state.
                # Use the account-scoped high-water mark when one already exists, otherwise
                # use current equity in memory for this cycle's drawdown calculation.
                account_scope = self.journal.account_scope_id(account)
                peak_key = (
                    self.journal.account_state_key("peak_equity", account)
                    if account_scope
                    else "peak_equity"
                )
                stored_peak = self.journal.get_state(peak_key, None)
                try:
                    stored_peak_value = float(stored_peak or 0.0)
                except (TypeError, ValueError):
                    stored_peak_value = 0.0
                peak_eq = max(0.0, float(account.equity), stored_peak_value)

            can_trade, halt_reason = self.execution.risk.can_trade_today(
                account=account,
                daily_loss_usd=daily_loss,
                peak_equity=peak_eq,
                daily_loss_reference_equity=daily_loss_reference_equity,
            )
            if not can_trade:
                # A realised daily-loss or equity-drawdown threshold blocks
                # new entries, but the runner remains alive to monitor and
                # protect any existing session-owned position.
                if self.auto_execute:
                    prior_reason = self.journal.get_state("ai_risk_pause_reason", None)
                    self.journal.set_state("ai_risk_pause_reason", halt_reason)
                    if prior_reason != halt_reason:
                        record_activity(self.journal, {
                            "category": "RISK_CONTROL",
                            "title": "New entries temporarily blocked by account risk control",
                            "message": (
                                f"{halt_reason} The condition is checked again on every runner cycle. "
                                "Entry scanning resumes automatically when the configured risk check passes. "
                                "Existing XAUUSD positions continue to be monitored and managed."
                            ),
                            "status": "blocked",
                        })
                self.status.last_error = halt_reason
                cycle_summary["entry_scanning"] = "paused_by_risk_limit"
                cycle_summary["risk_pause_reason"] = halt_reason
                cycle_summary["position_management"] = (
                    "still_active" if self.auto_execute else "skipped_read_only_dry_run"
                )
                self.status.cycles_completed += 1
                self.status.last_cycle_at = now.isoformat()
                session_state = self.journal.get_state("ai_session_status", {})
                if isinstance(session_state, dict) and session_state.get("active"):
                    session_state.update({
                        "analysis_cycles": self.status.cycles_completed,
                        "trades_executed": self.status.trades_executed,
                        "trades_rejected": self.status.trades_rejected,
                        "last_cycle_at": now.isoformat(),
                        "last_status": f"Account risk gate: {halt_reason}",
                    })
                    self.journal.set_state("ai_session_status", session_state)
                return cycle_summary

            # Release a previous risk block as soon as the current live check passes.
            # The account-owner pause is deliberately independent.
            if self.auto_execute:
                recovered_risk_reason = self.journal.get_state("ai_risk_pause_reason", None)
                if recovered_risk_reason:
                    self.journal.set_state("ai_risk_pause_reason", None)
                    if self.status.last_error == str(recovered_risk_reason):
                        self.status.last_error = None

            # A wide but fresh quote is not a market-data outage. Existing
            # XAUUSD positions have already passed through monitor_positions()
            # above; block only new entries while the spread exceeds its cap.
            if (
                self.auto_execute
                and self.settings.broker_type == "mt5_demo"
                and self.status.spread_entry_blocked
            ):
                cycle_summary["entry_scanning"] = "paused_by_spread"
                cycle_summary["entry_pause_reason"] = self.status.spread_block_reason
                cycle_summary["spread_points"] = self.status.market_spread_points
                cycle_summary["position_management"] = "still_active"
                self.status.cycles_completed += 1
                self.status.last_cycle_at = now.isoformat()
                session_state = self.journal.get_state("ai_session_status", {})
                if isinstance(session_state, dict) and session_state.get("active"):
                    session_state.update({
                        "analysis_cycles": self.status.cycles_completed,
                        "last_cycle_at": now.isoformat(),
                        "last_status": (
                            f"Waiting for XAUUSD spread to normalize: "
                            f"{self.status.spread_block_reason}"
                        ),
                    })
                    self.journal.set_state("ai_session_status", session_state)
                return cycle_summary

            # A user pause blocks new entries but deliberately keeps this
            # cycle's position monitoring, SL/TP reconciliation and trailing
            # management active.
            owner_pause = self.journal.get_state(
                "ai_owner_pause_entries",
                self.journal.get_state("ai_pause_entries", False),
            )
            if owner_pause:
                self.status.cycles_completed += 1
                self.status.last_cycle_at = now.isoformat()
                cycle_summary["entry_scanning"] = "paused_by_account_owner"
                cycle_summary["position_management"] = "still_active"
                session_state = self.journal.get_state("ai_session_status", {})
                if isinstance(session_state, dict) and session_state.get("active"):
                    session_state.update({
                        "analysis_cycles": self.status.cycles_completed,
                        "trades_executed": self.status.trades_executed,
                        "trades_rejected": self.status.trades_rejected,
                        "last_cycle_at": now.isoformat(),
                        "last_status": "New entries paused by account owner",
                    })
                    self.journal.set_state("ai_session_status", session_state)
                return cycle_summary

            # On MT5 demo, fresh Strategy Brain triggers are converted directly
            # to 3R proposals. Groq is not consulted; ExecutionEngine retains the
            # final account, quote, risk, spread, slippage, news and idempotency gates.
            if (
                self.auto_execute
                and getattr(self.settings, "autonomous_strategy_radar_execution", False)
            ):
                radar_result = await self._execute_strategy_radar_candidates(
                    account=account,
                    daily_loss_usd=daily_loss,
                    now=now,
                    cycle_summary=cycle_summary,
                )
                cycle_summary["strategy_radar_execution"] = radar_result
                self.status.cycles_completed += 1
                self.status.consecutive_errors = 0
                self.status.last_cycle_at = now.isoformat()
                self.status.last_error = None
                session_state = self.journal.get_state("ai_session_status", {})
                if isinstance(session_state, dict) and session_state.get("active"):
                    session_state.update({
                        "analysis_cycles": self.status.cycles_completed,
                        "trades_executed": self.status.trades_executed,
                        "trades_rejected": self.status.trades_rejected,
                        "last_cycle_at": now.isoformat(),
                        "last_status": (
                            "Strategy Brain submitted an XAUUSD demo order"
                            if radar_result.get("orders_submitted")
                            else f"Deterministic Strategy Brain: {radar_result.get('status')}"
                        ),
                        "execution_mode": "deterministic_strategy_radar",
                        "groq_required_for_entries": False,
                    })
                    self.journal.set_state("ai_session_status", session_state)
                return cycle_summary

            # 3. Rotate pair scan order so all pairs get fair evaluation
            n_syms = len(self.symbols)
            ordered_symbols = [
                self.symbols[(self._pair_cursor + i) % n_syms]
                for i in range(n_syms)
            ]
            self._pair_cursor = (self._pair_cursor + 1) % n_syms

            open_positions = await self.broker.get_positions()
            active_by_symbol: dict[str, set[str]] = {}
            for pos in open_positions:
                sym_key = pos.symbol
                st_set = active_by_symbol.setdefault(sym_key, set())
                if pos.magic == 202602:
                    st_set.add(SetupType.SCALP.value)
                elif pos.magic == 202601:
                    st_set.add(SetupType.SETUP.value)
                else:
                    rec = await self.journal.find_by_position(str(pos.ticket))
                    if rec and rec.metadata:
                        st_set.add(str(rec.metadata.get("setup_type") or "setup"))

            max_pos = int(self.settings.max_simultaneous_positions)
            for sym in ordered_symbols:
                if max_pos > 0 and len(open_positions) >= max_pos:
                    break
                self.status.active_symbol = sym
                try:
                    resolved_sym = await self.broker.resolve_symbol(sym)
                except Exception:
                    resolved_sym = sym
                active_setup_types = active_by_symbol.get(resolved_sym, set()) | active_by_symbol.get(sym, set())


                if self.settings.ai_trader_enabled and active_setup_types:
                    # Session-owned positions were already reviewed above, before
                    # daily-loss/drawdown entry gates. Never layer a second position.
                    continue
                priority_ready, priority_keys = self._strategy_brain_priority(now) if self.settings.ai_trader_enabled else (False, [])
                priority_used = False
                for st in self._active_types():
                    if max_pos > 0 and len(open_positions) >= max_pos:
                        break
                    if not self._cooldown_ready(sym, st, now):
                        if not priority_ready or priority_used:
                            continue
                        priority_used = True
                        if self.auto_execute:
                            self.journal.set_state("xau_strategy_brain_review_attempt", {
                                "at": now.isoformat(),
                                "keys": priority_keys,
                                "reason": "fresh_unreviewed_strategy_trigger",
                            })
                    if st.value in active_setup_types:
                        continue
                    self._last_eval[(sym, st)] = now
                    try:
                        proposal = await self.decision._evaluate(
                            setup_type=st,
                            symbol=sym,
                            persist=self.auto_execute,
                        )
                    except Exception as sym_exc:
                        log.warning("Evaluation skipped for %s [%s]: %s", sym, st.value, sym_exc)
                        continue

                    tech = proposal.technical_signal
                    fund = proposal.fundamental_assessment
                    sig_summary = {
                        "proposal_id": proposal.proposal_id,
                        "symbol": proposal.symbol,
                        "setup_type": st.value,
                        "direction": proposal.direction.value,
                        "timeframe": proposal.timeframe,
                        "entry_price": proposal.entry_price,
                        "stop_loss": proposal.stop_loss,
                        "take_profit": proposal.take_profit,
                        "lots": proposal.position_size_lots,
                        "confidence": proposal.confidence,
                        "rr": proposal.risk_reward_ratio,
                        "status": proposal.status.value,
                        "rejection_reason": proposal.rejection_reason,
                        "reasoning": proposal.reasoning,
                        "technical": ({
                            "score": tech.technical_score,
                            "evidence": list(tech.evidence or []),
                            "atr": tech.atr,
                            "invalidation": tech.invalidation,
                            "timeframe_alignment": tech.timeframe_alignment,
                            "market_regime": (
                                tech.market_conditions.condition.value
                                if tech.market_conditions else None
                            ),
                            "session": (
                                tech.market_conditions.session
                                if tech.market_conditions else None
                            ),
                        } if tech else None),
                        "fundamental": ({
                            "real_yields": fund.real_yields,
                            "dollar_strength": fund.dollar_strength,
                            "inflation_pressure": fund.inflation_pressure,
                            "fed_policy": fund.fed_policy,
                            "employment": fund.employment,
                            "vix_market_stress": fund.vix_market_stress,
                            "cftc_positioning": fund.cftc_positioning,
                            "news_risk": fund.news_risk,
                            "key_events": list(fund.key_events or []),
                            "supporting_factors": list(fund.supporting_factors or []),
                            "opposing_factors": list(fund.opposing_factors or []),
                            "net_bias": fund.net_bias,
                            "confidence": fund.confidence,
                            "timestamp": (
                                fund.timestamp.isoformat() if fund.timestamp else None
                            ),
                        } if fund else None),
                        "conflicting_evidence": list(proposal.conflicting_evidence or []),
                        "timestamp": now.isoformat(),
                    }
                    self.status.last_signals[f"{sym}:{st.value}"] = sig_summary
                    cycle_summary["proposals"].append(sig_summary)

                    if proposal.status == TradeStatus.REJECTED_RISK:
                        self.status.trades_rejected += 1
                        continue

                    if proposal.status == TradeStatus.PENDING_APPROVAL and proposal.direction in (
                        TradeDirection.BUY,
                        TradeDirection.SELL,
                    ):
                        if self.auto_execute:
                            proposal.status = TradeStatus.APPROVED
                            proposal.approved_by = f"autonomous_{st.value}"
                            proposal.approved_at = now
                            self.journal.save_proposal(proposal)
                            if self.settings.broker_type == "mt5_demo":
                                self.journal.set_state(
                                    f"autonomous_execution_authorized:{proposal.proposal_id}",
                                    {"authorized": True, "authorized_at": now.isoformat(), "mode": st.value},
                                )
                            news_blackout = (
                                proposal.fundamental_assessment is not None
                                and proposal.fundamental_assessment.news_risk == "high"
                                and st == SetupType.SCALP
                            )
                            rec = await self.execution.execute_proposal(
                                proposal=proposal,
                                account=account,
                                daily_loss_usd=daily_loss,
                                news_blackout_active=news_blackout,
                            )
                            exec_info = {
                                "trade_id": rec.trade_id,
                                "symbol": rec.symbol,
                                "setup_type": st.value,
                                "direction": rec.direction.value,
                                "status": rec.status.value,
                                "entry_price": rec.entry_price,
                                "lots": rec.position_size_lots,
                                "broker_order_id": rec.broker_order_id,
                                "rejection_reason": rec.rejection_reason,
                            }
                            cycle_summary["executions"].append(exec_info)
                            if rec.status == TradeStatus.OPEN:
                                self.status.trades_executed += 1
                                tracked_ids = self.journal.get_state("ai_session_trade_ids", [])
                                if not isinstance(tracked_ids, list):
                                    tracked_ids = []
                                if rec.trade_id not in tracked_ids:
                                    tracked_ids.append(rec.trade_id)
                                self.journal.set_state("ai_session_trade_ids", tracked_ids[-200:])
                                record_activity(self.journal, {
                                    "category": "EXECUTION",
                                    "title": f"{rec.direction.value.upper()} XAUUSD position OPENED",
                                    "message": (
                                        f"Confirmed broker position opened at {rec.entry_price}; "
                                        f"volume={rec.position_size_lots}; SL={rec.stop_loss}; "
                                        f"TP={rec.take_profit}; trade_id={rec.trade_id}."
                                    ),
                                    "trade_id": rec.trade_id,
                                    "direction": rec.direction.value,
                                    "entry": rec.entry_price,
                                    "stop_loss": rec.stop_loss,
                                    "take_profit": rec.take_profit,
                                    "volume": rec.position_size_lots,
                                    "status": "open",
                                })
                                active_setup_types.add(st.value)
                                open_positions = await self.broker.get_positions()
                                account = await self.broker.get_account()
                            elif rec.status in (TradeStatus.REJECTED_RISK, TradeStatus.FAILED):
                                self.status.trades_rejected += 1
                                record_activity(self.journal, {
                                    "category": "EXECUTION_BLOCKED",
                                    "title": "Trade proposal was not opened",
                                    "message": str(rec.rejection_reason or rec.status.value),
                                    "trade_id": rec.trade_id,
                                    "status": rec.status.value,
                                })

            self.status.cycles_completed += 1
            self.status.consecutive_errors = 0
            self.status.last_cycle_at = now.isoformat()
            self.status.last_error = None
            try:
                session_state = self.journal.get_state("ai_session_status", {})
                if isinstance(session_state, dict) and session_state.get("active"):
                    session_state.update({
                        "analysis_cycles": self.status.cycles_completed,
                        "trades_executed": self.status.trades_executed,
                        "trades_rejected": self.status.trades_rejected,
                        "last_cycle_at": now.isoformat(),
                        "last_status": (
                            "Entry scanning paused by account owner"
                            if self.journal.get_state("ai_pause_entries", False)
                            else "AI trader monitoring XAUUSD"
                        ),
                        "latest_analysis": self.journal.get_state("ai_latest_analysis", {}),
                    })
                    self.journal.set_state("ai_session_status", session_state)
            except Exception:
                log.debug("Could not persist AI session dashboard snapshot", exc_info=True)
            return cycle_summary
        except Exception as exc:
            log.exception("Autonomous cycle error: %s", exc)
            self.status.consecutive_errors += 1
            self.status.last_error = f"{type(exc).__name__}: {exc}"
            cycle_summary["error"] = self.status.last_error
            try:
                self.status.broker_connected = await self.broker.is_connected()
            except Exception:
                self.status.broker_connected = False
            record_activity(self.journal, {
                "category": "RUNNER_HEALTH",
                "title": "XAUUSD runner cycle failed; automatic retry scheduled",
                "message": (
                    f"{self.status.last_error} Consecutive errors={self.status.consecutive_errors}; "
                    "the runner will reconnect when necessary and retry with bounded backoff. "
                    "No persistent entry pause was applied."
                ),
                "status": "retrying",
                "consecutive_errors": self.status.consecutive_errors,
                "last_error": self.status.last_error,
            })
            try:
                session_state = self.journal.get_state("ai_session_status", {})
                if isinstance(session_state, dict) and session_state.get("active"):
                    session_state.update({
                        "last_error": str(exc),
                        "last_status": "Runner error; retry/backoff active",
                        "last_cycle_at": now.isoformat(),
                    })
                    self.journal.set_state("ai_session_status", session_state)
            except Exception:
                log.debug("Could not persist AI runner error snapshot", exc_info=True)
            return cycle_summary

    async def _refresh_gdelt_loop(self) -> None:
        """Refresh news and slow macro feeds independently of the MT5 polling loop."""
        # Official primary-source RSS is cheap and resilient; GDELT is only a
        # low-frequency discovery fallback because its public endpoint rate-limits.
        news_interval = max(900, int(getattr(self.settings, "ai_news_poll_seconds", 900)))
        gdelt_interval = 21600.0
        next_gdelt = asyncio.get_running_loop().time() + gdelt_interval
        next_fred = asyncio.get_running_loop().time() + 7200.0
        next_cftc = asyncio.get_running_loop().time() + 14400.0
        next_bls = asyncio.get_running_loop().time() + 3600.0

        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=news_interval)
                return
            except asyncio.TimeoutError:
                pass

            loop_time = asyncio.get_running_loop().time()
            tasks = [("official_rss", None)]
            if loop_time >= next_gdelt:
                tasks.append(("gdelt", None))
                next_gdelt = loop_time + gdelt_interval
            if loop_time >= next_fred:
                tasks.append(("fred", None))
                next_fred = loop_time + 7200.0
            if loop_time >= next_cftc:
                tasks.append(("cftc", None))
                next_cftc = loop_time + 14400.0
            if loop_time >= next_bls:
                tasks.append(("bls", None))
                next_bls = loop_time + 86400.0

            for provider, _ in tasks:
                try:
                    if provider == "official_rss":
                        from ..news_feeds import sync_official_news
                        result = await sync_official_news()
                    elif provider == "gdelt":
                        from ..market_intelligence import sync_gdelt_news
                        result = await sync_gdelt_news()
                    elif provider == "fred":
                        from ..market_intelligence import sync_fred
                        from datetime import timedelta
                        result = await sync_fred(
                            (datetime.now(timezone.utc) - timedelta(days=365)).date().isoformat()
                        )
                    elif provider == "cftc":
                        from ..market_intelligence import sync_cftc_gold
                        result = await sync_cftc_gold()
                    else:
                        from ..market_intelligence import sync_bls_macro
                        result = await sync_bls_macro()

                    record_activity(self.journal, {
                        "category": "MARKET_DATA",
                        "title": f"{provider.upper()} intelligence feed refreshed",
                        "message": (
                            f"Provider result: {result.get('status', 'completed')}; "
                            f"records={result.get('articles_stored', result.get('records', result.get('count', 'unknown')))}; "
                            f"failed_sources={result.get('failed_sources', [])}."
                        ),
                        "provider": provider,
                        "status": result.get("status", "completed"),
                    })
                except Exception as exc:
                    log.warning("%s background intelligence refresh failed: %s", provider, exc, exc_info=True)
                    record_activity(self.journal, {
                        "category": "DATA_WARNING",
                        "title": f"{provider.upper()} background refresh failed",
                        "message": f"{type(exc).__name__}: {exc}",
                        "provider": provider,
                        "status": "warning",
                    })

    async def run_forever(self, max_cycles: int | None = None) -> list[dict[str, Any]]:
        """Run autonomous cycles until stopped, safety-halted or max_cycles reached."""
        # Direct invocations start a fresh run. A background task clears the
        # event before scheduling itself, so an immediate owner stop must not
        # be overwritten when this coroutine begins.
        if asyncio.current_task() is not self._task:
            self._stop_event.clear()
        if not self.acquire_session_lock():
            raise BrokerError(
                "Another BULLIONYX process already holds the shared XAUUSD session lock."
            )
        self.status.running = True
        self.status.auto_execute = self.auto_execute
        self.status.mode = self.mode
        self.status.started_at = datetime.now(timezone.utc).isoformat()
        # A restarted dashboard runner must refresh every timeframe from the
        # current MT5 session instead of trusting in-memory candles from before
        # the process/agent interruption.
        self._brain_candles.clear()
        self._brain_last_bucket.clear()
        self._brain_last_fetch_at.clear()
        self._last_brain_scan_started_monotonic = None
        self.status.actual_scan_interval_seconds = None
        self.status.last_scan_duration_seconds = None
        self.status.actual_cycle_interval_seconds = None
        self.status.last_cycle_duration_seconds = None
        results: list[dict[str, Any]] = []
        gdelt_task: asyncio.Task | None = None
        radar_scan_task: asyncio.Task | None = None
        previous_cycle_started_monotonic: float | None = None

        try:
            if self.settings.ai_trader_enabled:
                gdelt_task = asyncio.create_task(self._refresh_gdelt_loop())
            self.journal.set_state("ai_stop_session", False)
            legacy_pause = bool(self.journal.get_state("ai_pause_entries", False))
            legacy_error_pause = bool(
                self.journal.get_state("ai_runner_error_pause", False)
            )
            legacy_risk_pause = self.journal.get_state("ai_risk_pause_reason", None)
            owner_pause = self.journal.get_state("ai_owner_pause_entries", None)
            if owner_pause is None:
                # Older releases stored owner, risk and runner-error pauses in
                # one boolean. Only migrate it as an owner pause when there is
                # no evidence that the old system generated the block.
                owner_pause = legacy_pause and not (
                    legacy_error_pause or bool(legacy_risk_pause)
                )
                self.journal.set_state("ai_owner_pause_entries", bool(owner_pause))
            else:
                owner_pause = bool(owner_pause)
            self.journal.set_state("ai_pause_entries", owner_pause)  # legacy display mirror
            if legacy_error_pause or legacy_risk_pause:
                self.journal.set_state(
                    "ai_pause_entries_recovered_at",
                    datetime.now(timezone.utc).isoformat(),
                )
            self.journal.set_state("ai_runner_error_pause", False)
            # Preserve prior BULLIONYX-owned positions across a dashboard
            # restart. The dashboard start gate only adopts positions already
            # linked to an open XAUUSD journal record.
            tracked_ids = self.journal.get_state("ai_session_trade_ids", [])
            if not isinstance(tracked_ids, list):
                self.journal.set_state("ai_session_trade_ids", [])
            self.status.consecutive_errors = 0
            self.journal.set_state("ai_session_status", {
                "active": True,
                "started_at": self.status.started_at,
                "symbol": "XAUUSD",
                "mode": (
                    "deterministic_strategy_radar"
                    if getattr(self.settings, "autonomous_strategy_radar_execution", False)
                    else ("groq_ai_primary" if self.settings.ai_trader_enabled else self.mode)
                ),
                "execution_mode": (
                    "deterministic_strategy_radar"
                    if getattr(self.settings, "autonomous_strategy_radar_execution", False)
                    else "ai_assisted"
                ),
                "groq_required_for_entries": not bool(
                    getattr(self.settings, "autonomous_strategy_radar_execution", False)
                ),
                "auto_execute": self.auto_execute,
                "managed_by": "dashboard_runner",
                "analysis_cycles": 0,
                "trades_executed": 0,
            })

            cycles = 0
            while not self._stop_event.is_set():
                loop = asyncio.get_running_loop()
                cycle_started_monotonic = loop.time()
                if previous_cycle_started_monotonic is not None:
                    self.status.actual_cycle_interval_seconds = round(
                        max(0.0, cycle_started_monotonic - previous_cycle_started_monotonic), 3
                    )
                previous_cycle_started_monotonic = cycle_started_monotonic
                try:
                    if not await self.broker.is_connected():
                        await self.broker.connect()
                    self.status.broker_connected = await self.broker.is_connected()
                    if (
                        radar_scan_task is None
                        and self.auto_execute
                        and self.settings.broker_type == "mt5_demo"
                        and getattr(self.settings, "autonomous_strategy_radar_execution", False)
                    ):
                        # Seed the first snapshot before the execution cycle, then
                        # keep updating candle transitions independently of slower
                        # position management/account/risk work.
                        self._radar_scanner_active = True
                        await self._scan_strategy_brain()
                        radar_scan_task = asyncio.create_task(
                            self._strategy_radar_poll_loop(),
                            name="bullionyx-xauusd-radar-poll",
                        )
                        self._radar_scan_task = radar_scan_task
                    result = await self.run_cycle()
                except Exception as exc:
                    log.exception("Autonomous loop connection/cycle error: %s", exc)
                    self.status.consecutive_errors += 1
                    self.status.broker_connected = False
                    self.status.last_error = f"{type(exc).__name__}: {exc}"
                    result = {"status": "error", "error": self.status.last_error}
                    record_activity(self.journal, {
                        "category": "RUNNER_HEALTH",
                        "title": "XAUUSD runner connection/cycle error; retrying",
                        "message": (
                            f"{self.status.last_error} Consecutive errors={self.status.consecutive_errors}; "
                            "the next cycle will reconnect and retry with bounded backoff."
                        ),
                        "status": "retrying",
                        "consecutive_errors": self.status.consecutive_errors,
                        "last_error": self.status.last_error,
                    })

                self.status.last_cycle_duration_seconds = round(
                    max(0.0, asyncio.get_running_loop().time() - cycle_started_monotonic), 3
                )
                results.append(result)
                if len(results) > 200:
                    del results[:-200]
                cycles += 1
                if result.get("status") == "halted" or result.get("halted"):
                    self.status.last_error = str(
                        result.get("reason") or result.get("halted")
                        or "Deterministic safety gate halted the AI runner."
                    )
                    log.error("Autonomous AI runner halted by safety gate: %s", self.status.last_error)
                    break
                if max_cycles is not None and cycles >= max_cycles:
                    break

                base_wait = max(
                    0.1 if getattr(self.settings, "autonomous_strategy_radar_execution", False) else 0.5,
                    self.poll_seconds,
                )
                if self.status.consecutive_errors > 0 and max_cycles is None:
                    wait_seconds = min(
                        60.0,
                        base_wait * (2 ** min(self.status.consecutive_errors, 4)),
                    )
                else:
                    elapsed = asyncio.get_running_loop().time() - cycle_started_monotonic
                    wait_seconds = max(0.0, base_wait - elapsed)
                if wait_seconds <= 0:
                    continue
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=wait_seconds)
                except asyncio.TimeoutError:
                    continue

        finally:
            # Each cleanup stage is isolated so a journal/Groq/broker error
            # cannot prevent lock release or the remaining safety cleanup.
            if radar_scan_task is not None:
                radar_scan_task.cancel()
                try:
                    await radar_scan_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    log.exception("Independent XAUUSD radar poll failed during shutdown")
            self._radar_scanner_active = False
            self._radar_scan_task = None

            if gdelt_task is not None:
                gdelt_task.cancel()
                try:
                    await gdelt_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    log.exception("GDELT background task failed during shutdown")

            # Stopping the autonomous engine does not liquidate trades.
            # Every BULLIONYX order is submitted with a broker-side stop-loss;
            # any open positions remain at MT5 with their existing SL/TP. Active
            # AI review/trailing management resumes only when the engine is
            # started again.
            try:
                if self.auto_execute and await self.broker.is_connected():
                    open_positions = await self.broker.get_positions("XAUUSD")
                    if open_positions:
                        unprotected = [
                            str(position.ticket)
                            for position in open_positions
                            if position.sl is None
                        ]
                        record_activity(self.journal, {
                            "category": "AUTONOMOUS_STOP",
                            "title": "Autonomous engine stopped; XAUUSD positions remain open",
                            "message": (
                                f"{len(open_positions)} XAUUSD position(s) remain open at the broker. "
                                "No forced close was submitted. Existing broker-side SL/TP remain in place; "
                                "AI reviews and trailing management are paused until automation restarts."
                                + (
                                    f" WARNING: positions without a broker-side stop-loss: {', '.join(unprotected)}."
                                    if unprotected else ""
                                )
                            ),
                            "status": "warning" if unprotected else "stopped",
                            "open_position_tickets": [str(position.ticket) for position in open_positions],
                            "unprotected_tickets": unprotected,
                        })
            except Exception:
                log.exception("Could not verify remaining broker positions during autonomous shutdown")

            try:
                if await self.broker.is_connected():
                    await self.broker.disconnect()
            except Exception:
                log.exception("Broker disconnect failed during runner shutdown")
            finally:
                self.status.running = False
                self.status.broker_connected = False
                try:
                    self.release_session_lock()
                except Exception:
                    log.exception("Autonomous session lock release failed")

            # Persist the final snapshot only after the runtime flags and broker
            # lifecycle have reached their stopped state. Otherwise the durable
            # session can say active=false while last_runner_status says running=true.
            try:
                prior_session = self.journal.get_state("ai_session_status", {})
                if isinstance(prior_session, dict):
                    prior_session.update({
                        "active": False,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                        "last_runner_status": self.status.to_dict(),
                    })
                    self.journal.set_state("ai_session_status", prior_session)
            except Exception:
                log.exception("Could not persist final autonomous session status")

        return results

    def start_background(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self.status.running = True
        self._task = asyncio.create_task(self.run_forever())
        self._task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: asyncio.Task) -> None:
        self.status.running = False
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                log.error("Autonomous background task exited with error: %s", exc)
                self.status.last_error = str(exc)

    def stop(self) -> None:
        """Request a clean stop after the current analysis/execution cycle."""
        self._stop_event.set()