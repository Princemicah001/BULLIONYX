"""BULLIONYX Trading Dashboard API.

Provides REST + WebSocket endpoints for live prices, broker candles, open
positions, persistent trade proposals (setup & scalp), approve/reject/execute
controls, autonomous runner management, emergency kill switch, trade journal,
performance analytics, and backtesting / walk-forward evaluation.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from ..config import apply_autonomous_demo_profile, get_settings
from ..security import LocalOrTokenAuthMiddleware
from .broker import Broker, BrokerError, MT5Broker, create_broker, timeframe_to_minutes
from .mt5_sync import MT5TradeSynchronizer
from .decision import DecisionEngine
from .execution import ExecutionEngine
from .journal import TradeJournal
from .backtest import BacktestEngine
from .runner import AutonomousTrader
from .ai_analyst import AITradingAnalyst, record_activity
from .types import SetupType, TradeStatus
from .supervisor_routes import router as supervisor_router

log = logging.getLogger(__name__)


def _autonomous_demo_enabled() -> bool:
    return os.getenv("BULLIONYX_ENABLE_AUTONOMOUS_DEMO", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }


@asynccontextmanager
async def _dashboard_lifespan(_app: FastAPI):
    # MT5 history synchronisation is started lazily after /api/v1/connection
    # has verified the real terminal and expected demo server. Health probes
    # must not initialise MT5 or touch the journal.
    global _mt5_sync_task
    yield
    sync_task = _mt5_sync_task
    _mt5_sync_task = None
    if sync_task is not None:
        sync_task.cancel()
        await asyncio.gather(sync_task, return_exceptions=True)
    # Stop the in-process autonomous loop before tearing down its MT5 broker.
    if _runner is not None:
        _runner.stop()
        task = _runner._task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=30.0)
            except asyncio.TimeoutError:
                log.warning("Autonomous runner did not stop within 30 seconds; cancelling during dashboard shutdown.")
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            except Exception:
                log.exception("Autonomous runner shutdown raised an error")
    if _broker is not None:
        try:
            if await _broker.is_connected():
                await _broker.disconnect()
        except Exception:
            log.exception("Dashboard broker disconnect failed during shutdown")


dashboard_app = FastAPI(
    title="BULLIONYX — Trading Dashboard",
    version="1.1.0",
    description="Live XAUUSD trading dashboard: charts, setups, scalps, risk controls, autonomous demo trading.",
    lifespan=_dashboard_lifespan,
)
dashboard_app.add_middleware(
    LocalOrTokenAuthMiddleware,
    token_getter=lambda: {
        "admin": get_settings().api_auth_token,
        "read": get_settings().api_read_token,
    },
    allow_loopback=get_settings().api_auth_allow_loopback,
)
dashboard_app.include_router(supervisor_router)


@dashboard_app.middleware("http")
async def log_dashboard_control_latency(request: Request, call_next):
    started = time.perf_counter()
    is_control = request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path.startswith("/api/v1/")
    try:
        response = await call_next(request)
    except Exception:
        if is_control:
            log.exception("DASHBOARD CONTROL %s %s failed after %.1fms", request.method, request.url.path, (time.perf_counter() - started) * 1000)
        raise
    if is_control:
        log.info(
            "DASHBOARD CONTROL %s %s -> %s in %.1fms",
            request.method,
            request.url.path,
            response.status_code,
            (time.perf_counter() - started) * 1000,
        )
    return response


# ---------------------------------------------------------------------------
# Shared dashboard runtime state
# ---------------------------------------------------------------------------
_broker: Broker | None = None
_journal: TradeJournal | None = None
_execution: ExecutionEngine | None = None
_runner: AutonomousTrader | None = None
_mt5_synchronizer: MT5TradeSynchronizer | None = None
_mt5_sync_task: asyncio.Task | None = None
_broker_last_error: str | None = None
# Volatile mirror for the liveness endpoint. The durable journal remains the
# authority for execution guards and /api/v1/connection.
_emergency_shutdown_runtime: bool | None = None
_state_lock = asyncio.Lock()
_ai_chat_lock = asyncio.Lock()


async def get_broker() -> Broker:
    """Return the shared broker without serializing healthy heartbeat checks.

    The lifecycle lock protects only lazy construction/reconnection. Dashboard
    polling, MT5 history sync and runner startup all request this dependency;
    holding the lock while checking an already-connected terminal caused
    unrelated requests to queue behind a slow RPyC heartbeat.
    """
    global _broker, _broker_last_error
    settings = get_settings()

    existing = _broker
    if existing is not None:
        try:
            if await existing.is_connected():
                return existing
        except Exception as exc:
            _broker_last_error = f"{type(exc).__name__}: {exc}"

    lock_timeout = float(settings.mt5_connect_timeout_seconds + settings.mt5_heartbeat_timeout_seconds + 2.0)
    try:
        await asyncio.wait_for(_state_lock.acquire(), timeout=lock_timeout)
    except asyncio.TimeoutError as exc:
        raise RuntimeError(
            f"Timed out waiting {lock_timeout:.1f}s for the broker lifecycle lock"
        ) from exc
    try:
        if _broker is None:
            _broker = create_broker(settings.broker_type, symbol=settings.mt5_symbol)
        try:
            connected = await _broker.is_connected()
        except Exception:
            connected = False
        if not connected:
            try:
                await _broker.connect()
                if await _broker.is_connected():
                    _broker_last_error = None
                else:
                    _broker_last_error = "Broker connect returned but active heartbeat failed"
            except Exception as exc:
                _broker_last_error = f"{type(exc).__name__}: {exc}"
                log.warning("Dashboard broker connect failed: %s", exc)
        return _broker
    finally:
        _state_lock.release()


async def _require_expected_demo_server(broker: Broker) -> None:
    """Prevent dashboard analysis from silently using another terminal account."""
    settings = get_settings()
    # Unit tests and local UI previews may inject an in-memory MockBroker
    # while the process environment is configured for MT5 demo. It has no
    # MT5 account server to verify; execution-write guards still reject it.
    if settings.broker_type != "mt5_demo" or not isinstance(broker, MT5Broker):
        return
    expected_server = str(settings.mt5_server or "").strip()
    if not expected_server:
        raise HTTPException(
            status_code=403,
            detail="MT5_SERVER must identify the intended MT5 demo server before market data can be used.",
        )
    if not bool(getattr(broker, "demo_only", False)):
        raise HTTPException(status_code=403, detail="Active broker is not an MT5 demo-only broker.")
    if not await broker.is_connected():
        raise HTTPException(status_code=503, detail="MT5 broker heartbeat failed.")
    account = await broker.get_account()
    actual_server = str(account.server or "").strip()
    if actual_server.casefold() != expected_server.casefold():
        raise HTTPException(
            status_code=403,
            detail=f"Wrong MT5 account server: expected {expected_server!r}, received {actual_server!r}.",
        )


async def _require_safe_demo_writes() -> Broker:
    """Fail closed for every dashboard route capable of changing broker state."""
    settings = get_settings()
    # MockBroker is an in-memory simulator and cannot reach a trading account.
    if settings.broker_type == "mock":
        return await get_broker()
    if settings.broker_type != "mt5_demo":
        raise HTTPException(status_code=403, detail="Only MT5 demo accounts are permitted.")
    if settings.allow_live_trading:
        raise HTTPException(status_code=403, detail="Execution blocked: ALLOW_LIVE_TRADING must be false.")
    expected_server = str(settings.mt5_server or "").strip()
    if not expected_server:
        raise HTTPException(status_code=403, detail="Execution blocked: MT5_SERVER must identify the intended MT5 demo server.")
    enabled = os.getenv("BULLIONYX_ENABLE_DEMO_TRADING", "false").strip().lower()
    if enabled not in {"1", "true", "yes", "on"}:
        raise HTTPException(status_code=403, detail="Demo order writes are disabled.")
    broker = await get_broker()
    if not isinstance(broker, MT5Broker) or not bool(getattr(broker, "demo_only", False)):
        raise HTTPException(status_code=403, detail="Execution blocked: active broker is not demo-only.")
    try:
        # A dashboard process restart creates a fresh isolated MT5 worker.
        # Start/recover that supervised worker before declaring its heartbeat
        # failed; connect() remains responsible for the actual MT5/RPyC checks.
        if not await broker.is_connected():
            await broker.connect()
        if not await broker.is_connected():
            raise HTTPException(status_code=503, detail="Execution blocked: MT5 heartbeat failed after reconnect.")
        account = await broker.get_account()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Execution blocked: supervised MT5 agent could not start or reconnect: {type(exc).__name__}: {exc}",
        ) from exc
    actual_server = str(account.server or "").strip()
    if actual_server.casefold() != expected_server.casefold():
        raise HTTPException(
            status_code=403,
            detail=f"Execution blocked: expected MT5 server {expected_server!r}, received {actual_server!r}.",
        )
    return broker


def get_journal() -> TradeJournal:
    global _journal
    if _journal is None:
        _journal = TradeJournal()
    return _journal


async def get_execution() -> ExecutionEngine:
    global _execution
    broker = await get_broker()
    journal = get_journal()
    if _execution is None:
        _execution = ExecutionEngine(broker=broker, journal=journal)
    else:
        _execution.broker = broker
    return _execution


async def get_runner() -> AutonomousTrader:
    global _runner
    broker = await get_broker()
    journal = get_journal()
    if _runner is None:
        _runner = AutonomousTrader(broker=broker, journal=journal)
    else:
        _runner.broker = broker
    return _runner


async def get_mt5_synchronizer() -> MT5TradeSynchronizer:
    global _mt5_synchronizer
    broker = await get_broker()
    journal = get_journal()
    if _mt5_synchronizer is None or _mt5_synchronizer.broker is not broker:
        _mt5_synchronizer = MT5TradeSynchronizer(broker=broker, journal=journal)
    return _mt5_synchronizer


async def _dashboard_mt5_sync_loop() -> None:
    settings = get_settings()
    interval = max(10.0, float(settings.mt5_sync_interval_seconds))
    while True:
        try:
            broker = await get_broker()
            if not isinstance(broker, MT5Broker):
                log.debug("MT5 history sync skipped: injected broker is not an MT5 broker.")
                await asyncio.sleep(interval)
                continue
            synchronizer = await get_mt5_synchronizer()
            await synchronizer.sync_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Background MT5 deal/position sync failed; previous journal state retained.")
        await asyncio.sleep(interval)


def _ensure_dashboard_mt5_sync_task() -> None:
    """Start read-only history sync only after the intended MT5 demo is verified."""
    global _mt5_sync_task
    if _mt5_sync_task is None or _mt5_sync_task.done():
        _mt5_sync_task = asyncio.create_task(
            _dashboard_mt5_sync_loop(),
            name="bullionyx-mt5-history-sync",
        )


def reset_dashboard_state(broker: Broker | None = None, journal: TradeJournal | None = None) -> None:
    """Helper used by tests to inject isolated broker/journal instances."""
    global _broker, _journal, _execution, _runner, _mt5_synchronizer, _broker_last_error
    global _emergency_shutdown_runtime
    _emergency_shutdown_runtime = None
    _broker = broker
    _journal = journal
    _mt5_synchronizer = None
    _broker_last_error = None
    _execution = ExecutionEngine(broker=broker, journal=journal) if (broker is not None or journal is not None) else None
    _runner = AutonomousTrader(broker=broker, journal=journal) if (broker is not None or journal is not None) else None


class ConnectionManager:
    def __init__(self):
        self.active: list[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active:
            self.active.remove(websocket)


manager = ConnectionManager()


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------
class ApproveRequest(BaseModel):
    proposal_id: str
    approved_by: str = "human"


class RejectRequest(BaseModel):
    proposal_id: str
    reason: str = "Rejected via dashboard"
    rejected_by: str = "human"


class ExecuteRequest(BaseModel):
    proposal_id: str


class CloseRequest(BaseModel):
    trade_id: str
    reason: str = "dashboard_close"


class RunnerStartRequest(BaseModel):
    mode: str = "both"  # setup | scalp | both
    symbols: list[str] | None = None
    poll_seconds: float | None = None
    auto_execute: bool = True


class KillSwitchRequest(BaseModel):
    enabled: bool


class BacktestRequest(BaseModel):
    symbol: str | None = None
    timeframe: str = "M15"
    setup_type: str = "setup"  # setup | scalp
    start: str | None = None
    end: str | None = None
    equity: float = 10000.0
    walk_forward: bool = False
    oos_split: float | None = None

class AIChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    context_items: list[str] = Field(default_factory=list, max_length=3)


class AIControlRequest(BaseModel):
    action: str = Field(min_length=3, max_length=32)


def _serialize_proposal(proposal) -> dict[str, Any]:
    return {
        "proposal_id": proposal.proposal_id,
        "symbol": proposal.symbol,
        "setup_type": proposal.setup_type.value,
        "timeframe": proposal.timeframe,
        "direction": proposal.direction.value,
        "entry_price": proposal.entry_price,
        "stop_loss": proposal.stop_loss,
        "take_profit": proposal.take_profit,
        "position_size_lots": proposal.position_size_lots,
        "risk_amount_usd": proposal.risk_amount_usd,
        "risk_reward_ratio": proposal.risk_reward_ratio,
        "confidence": proposal.confidence,
        "status": proposal.status.value,
        "invalidation": proposal.invalidation,
        "rejection_reason": proposal.rejection_reason,
        "reasoning": proposal.reasoning,
        "evidence": proposal.evidence,
        "conflicting_evidence": proposal.conflicting_evidence,
        "fundamental": {
            "net_bias": proposal.fundamental_assessment.net_bias,
            "confidence": proposal.fundamental_assessment.confidence,
            "supporting": proposal.fundamental_assessment.supporting_factors,
            "opposing": proposal.fundamental_assessment.opposing_factors,
        } if proposal.fundamental_assessment else None,
        "market_conditions": {
            "condition": proposal.market_conditions.condition.value,
            "trend_direction": proposal.market_conditions.trend_direction,
            "trend_strength": proposal.market_conditions.trend_strength,
            "session": proposal.market_conditions.session,
            "support": proposal.market_conditions.support_levels,
            "resistance": proposal.market_conditions.resistance_levels,
        } if proposal.market_conditions else None,
        "timestamp": proposal.timestamp.isoformat() if proposal.timestamp else None,
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@dashboard_app.get("/")
async def dashboard_root():
    html_path = Path(__file__).parent / "dashboard.html"
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


@dashboard_app.get("/health")
async def health():
    """Cheap process-liveness probe; never opens MT5 or touches the journal.

    Broker/account readiness is checked separately by /api/v1/connection and
    by the autonomous runner's start preflight. Keeping this endpoint local and
    dependency-free prevents slow MT5/RPyC startup from looking like a dead
    dashboard process to the service supervisor.
    """
    settings = get_settings()
    return {
        "status": "ok",
        "service": "bullionyx-dashboard",
        "broker_connected": bool(getattr(_broker, "_connected", False)),
        "broker_type": settings.broker_type,
        "symbol": settings.mt5_symbol,
        "last_error": _broker_last_error,
        "journal_backend": settings.journal_backend,
        "emergency_shutdown": bool(
            settings.emergency_shutdown or _emergency_shutdown_runtime is True
        ),
    }


@dashboard_app.get("/api/v1/connection")
async def connection_status():
    """Report terminal/account linkage separately from live XAUUSD feed readiness.

    A stale market tick must degrade market readiness, not hide a successfully
    authenticated terminal or take the dashboard and its supervisor offline.
    All execution paths continue to require a fresh quote.
    """
    settings = get_settings()
    broker = await get_broker()
    connected = await broker.is_connected()
    result: dict[str, Any] = {
        "status": "connected" if connected else "disconnected",
        "connected": connected,
        "session_ready": False,
        "system_linked": False,
        "login_verified": False,
        "terminal_connected": False,
        "terminal_trade_allowed": False,
        "terminal_tradeapi_disabled": True,
        "broker_type": settings.broker_type,
        "backend": getattr(broker, "_backend", None),
        "symbol": settings.mt5_symbol,
        "bridge_host": settings.mt5linux_host if settings.broker_type.startswith("mt5") else None,
        "bridge_port": settings.mt5linux_port if settings.broker_type.startswith("mt5") else None,
        "demo_only": settings.broker_type == "mt5_demo",
        "expected_demo_server": settings.mt5_server,
        "account_server_verified": False,
        "market_data_verified": False,
        "execution_safety_verified": (
            settings.broker_type == "mt5_demo"
            and not settings.allow_live_trading
        ),
        "live_trading_allowed_setting": bool(settings.allow_live_trading),
        "live_trading_supported_by_app": False,
        "human_approval_required": bool(settings.require_human_approval),
        "demo_writes_enabled": os.getenv("BULLIONYX_ENABLE_DEMO_TRADING", "false").strip().lower() in {"1", "true", "yes", "on"},
        "autonomous_demo_enabled": _autonomous_demo_enabled(),
        "ai_trader_enabled": bool(settings.ai_trader_enabled),
        "autonomous_strategy_radar_execution": bool(
            getattr(settings, "autonomous_strategy_radar_execution", False)
        ),
        "emergency_shutdown": bool(settings.emergency_shutdown or get_journal().get_state("emergency_shutdown", False)),
        "trading_ready": False,
        "last_error": _broker_last_error,
    }
    if not connected:
        return result

    try:
        await _require_expected_demo_server(broker)
        if isinstance(broker, MT5Broker):
            _ensure_dashboard_mt5_sync_task()

        account = await broker.get_account()
        is_real_mt5 = isinstance(broker, MT5Broker)
        terminal = (
            await broker.get_terminal_status()
            if is_real_mt5
            else {
                "connected": False,
                "trade_allowed": False,
                "tradeapi_disabled": True,
                "name": "Mock broker (simulation)",
                "company": "",
                "build": 0,
            }
        )

        account_server_verified = (
            settings.broker_type == "mt5_demo"
            and bool(settings.mt5_server)
            and str(account.server or "").casefold() == str(settings.mt5_server).strip().casefold()
        )
        terminal_connected = bool(terminal.get("connected"))
        login_verified = bool(account.login)
        terminal_trade_allowed = bool(terminal.get("trade_allowed"))
        terminal_tradeapi_disabled = bool(terminal.get("tradeapi_disabled", True))

        # Publish the identity and terminal facts before reading market data.
        # get_price() deliberately raises for stale ticks, so doing this later
        # made a connected account look indistinguishable from a dead terminal.
        result.update({
            "status": "degraded",
            "login_verified": login_verified,
            "terminal_connected": terminal_connected,
            "terminal_trade_allowed": terminal_trade_allowed,
            "terminal_tradeapi_disabled": terminal_tradeapi_disabled,
            "account_server_verified": account_server_verified,
            "demo_mode_verified": settings.broker_type == "mt5_demo",
            "account": {
                "login_suffix": str(account.login)[-4:],
                "server": account.server,
                "currency": account.currency,
                "balance": account.balance,
                "equity": account.equity,
                "trade_allowed": account.trade_allowed,
            },
            "terminal": {
                "connected": terminal_connected,
                "trade_allowed": terminal_trade_allowed,
                "tradeapi_disabled": terminal_tradeapi_disabled,
                "name": terminal.get("name", ""),
                "company": terminal.get("company", ""),
                "build": terminal.get("build", 0),
            },
        })

        spec = await broker.get_instrument_spec(settings.mt5_symbol)
        quote = None
        quote_error = None
        quote_age_seconds = None
        quote_fresh = False
        try:
            quote = await broker.get_price(settings.mt5_symbol)
            quote_age_seconds = (datetime.now(timezone.utc) - quote.timestamp).total_seconds()
            quote_fresh = not quote.is_stale(settings.max_tick_age_seconds)
            if not quote_fresh:
                quote_error = (
                    f"XAUUSD quote is not fresh ({quote_age_seconds:.1f}s old; "
                    f"maximum {float(settings.max_tick_age_seconds):.1f}s)."
                )
        except Exception as exc:
            quote_error = f"{type(exc).__name__}: {exc}"

        # Historical M1 bars remain useful for the dashboard while the market
        # is closed. They are never sufficient for session_ready or execution.
        bars = []
        bars_error = None
        latest_bar_age_seconds = None
        bars_fresh = False
        try:
            bars = await broker.get_candles(
                settings.mt5_symbol,
                timeframe="M1",
                count=2,
                allow_stale=True,
            )
            if bars:
                latest_bar_age_seconds = (
                    datetime.now(timezone.utc) - bars[-1].timestamp
                ).total_seconds()
                maximum_bar_age = (
                    timeframe_to_minutes("M1") * 60.0
                    + float(settings.max_tick_age_seconds)
                )
                bars_fresh = (
                    latest_bar_age_seconds >= -5.0
                    and latest_bar_age_seconds <= maximum_bar_age
                )
        except Exception as exc:
            bars_error = f"{type(exc).__name__}: {exc}"

        market_data_verified = bool(quote_fresh and bars_fresh)
        session_ready = bool(
            connected
            and market_data_verified
            and (
                (
                    settings.broker_type == "mock"
                    and not is_real_mt5
                )
                or (
                    is_real_mt5
                    and account_server_verified
                    and login_verified
                    and terminal_connected
                )
            )
        )

        execution_blockers: list[str] = []
        if settings.broker_type == "mock" or not is_real_mt5:
            execution_blockers.append(
                "Mock broker telemetry is read-only; a verified MT5 demo adapter is required for trading"
            )
        if not account_server_verified and settings.broker_type == "mt5_demo":
            execution_blockers.append("The connected account does not match the configured MT5 demo server")
        if not terminal_connected and is_real_mt5:
            execution_blockers.append("MT5 terminal is not connected to its trade server")
        if not login_verified:
            execution_blockers.append("MT5 account login is not verified")
        if not quote_fresh:
            execution_blockers.append("A fresh executable XAUUSD quote is unavailable")
        if not bars_fresh:
            execution_blockers.append("Fresh XAUUSD M1 market data is unavailable")
        if not account.trade_allowed:
            execution_blockers.append("MT5 account trade permission is disabled")
        if not terminal_trade_allowed:
            execution_blockers.append("MT5 terminal Algo Trading permission is disabled")
        if terminal_tradeapi_disabled:
            execution_blockers.append("MT5 terminal trade API is disabled")
        if not spec.trade_allowed:
            execution_blockers.append("XAUUSD is not tradeable on this account")
        if settings.allow_live_trading:
            execution_blockers.append("ALLOW_LIVE_TRADING must remain false")
        if not result["demo_writes_enabled"]:
            execution_blockers.append("BULLIONYX_ENABLE_DEMO_TRADING must be true")
        if not result["autonomous_demo_enabled"]:
            execution_blockers.append("BULLIONYX_ENABLE_AUTONOMOUS_DEMO must be true")
        if not result["ai_trader_enabled"]:
            execution_blockers.append("AI_TRADER_ENABLED must be true")
        if result["human_approval_required"]:
            execution_blockers.append("REQUIRE_HUMAN_APPROVAL must be false for unattended execution")
        if result["emergency_shutdown"]:
            execution_blockers.append("Emergency shutdown is active")

        trading_ready = bool(
            is_real_mt5
            and settings.broker_type == "mt5_demo"
            and session_ready
            and not execution_blockers
        )
        result.update({
            "execution_blockers": execution_blockers,
            "status": (
                "connected"
                if session_ready and (is_real_mt5 or settings.broker_type == "mock")
                else "degraded"
            ),
            "session_ready": session_ready,
            "system_linked": bool(
                connected
                and (
                    (settings.broker_type == "mock" and not is_real_mt5)
                    or (
                        is_real_mt5
                        and account_server_verified
                        and login_verified
                        and terminal_connected
                    )
                )
            ),
            "market_data_verified": market_data_verified,
            "trading_ready": trading_ready,
            "market": {
                "symbol": quote.symbol if quote else settings.mt5_symbol,
                "bid": quote.bid if quote else None,
                "ask": quote.ask if quote else None,
                "mid": quote.mid if quote else None,
                "spread_price": quote.spread_price if quote else None,
                "spread_points": quote.spread_points if quote else None,
                "quote_time": quote.timestamp.isoformat() if quote else None,
                "quote_age_seconds": round(quote_age_seconds, 2) if quote_age_seconds is not None else None,
                "quote_stale": not quote_fresh,
                "quote_error": quote_error,
                "digits": spec.digits,
                "point": spec.point,
                "tick_size": spec.tick_size,
                "contract_size": spec.contract_size,
                "min_lot": spec.min_lot,
                "max_lot": spec.max_lot,
                "lot_step": spec.lot_step,
                "trade_allowed": spec.trade_allowed,
                "one_minute_candles": len(bars),
                "latest_bar_age_seconds": (
                    round(latest_bar_age_seconds, 2)
                    if latest_bar_age_seconds is not None else None
                ),
                "bars_fresh": bars_fresh,
                "bars_error": bars_error,
            },
        })

        if not session_ready:
            problems = [
                item for item in (quote_error, bars_error) if item
            ]
            result["last_error"] = (
                "; ".join(problems)
                if problems
                else "MT5 terminal/account is connected, but fresh XAUUSD market data is not available."
            )
        elif not trading_ready:
            result["last_error"] = (
                "MT5 demo session is synchronized, but unattended execution is blocked: "
                + "; ".join(execution_blockers)
            )
    except Exception as exc:
        result["status"] = "degraded"
        result["last_error"] = f"{type(exc).__name__}: {exc}"
        log.warning("MT5 dashboard synchronization check failed: %s", exc)
    return result

@dashboard_app.get("/api/v1/account")
async def get_account():
    broker = await get_broker()
    if not await broker.is_connected():
        raise HTTPException(status_code=503, detail="Broker not connected")
    await _require_expected_demo_server(broker)
    acc = await broker.get_account()
    journal = get_journal()
    daily_loss = await journal.get_daily_loss_usd()
    settings = get_settings()
    autonomous_balance_profile = (
        settings.broker_type == "mt5_demo"
        and bool(getattr(settings, "autonomous_strategy_radar_execution", False))
    )
    peak_equity = (
        None
        if autonomous_balance_profile
        else journal.update_peak_equity(acc.equity, account=acc)
    )
    risk_reference = "current_mt5_balance" if autonomous_balance_profile else "current_equity"
    risk_reference_balance = float(acc.balance if autonomous_balance_profile else acc.equity)
    return {
        "login": acc.login,
        "balance": acc.balance,
        "equity": acc.equity,
        "profit": acc.profit,
        "margin": acc.margin,
        "account_source": "MT5 account_info()" if isinstance(broker, MT5Broker) else "broker account snapshot",
        "free_margin": acc.free_margin,
        "margin_level": acc.margin_level,
        "currency": acc.currency,
        "leverage": acc.leverage,
        "server": acc.server,
        "trade_allowed": acc.trade_allowed,
        "daily_loss_usd": daily_loss,
        "risk_reference": risk_reference,
        "risk_reference_balance": round(risk_reference_balance, 2),
        "peak_equity": peak_equity,
        "updated_at": acc.updated_at.isoformat() if acc.updated_at else None,
    }


@dashboard_app.get("/api/v1/price")
async def get_price(symbol: str | None = None):
    settings = get_settings()
    sym = symbol or settings.mt5_symbol
    broker = await get_broker()
    if not await broker.is_connected():
        raise HTTPException(status_code=503, detail="Broker not connected")
    await _require_expected_demo_server(broker)
    try:
        px = await broker.get_price(sym)
        spec = await broker.get_instrument_spec(sym)
    except BrokerError as exc:
        log.info("Fresh %s quote unavailable: %s", sym, exc)
        raise HTTPException(
            status_code=503,
            detail=f"Fresh {sym} market data unavailable: {exc}",
        ) from exc
    return {
        "symbol": px.symbol,
        "bid": px.bid,
        "ask": px.ask,
        "mid": px.mid,
        "spread": px.spread_price,
        "spread_price": px.spread_price,
        "spread_points": px.spread_points,
        "point": px.point,
        "timestamp": px.timestamp.isoformat(),
        "spec": {
            "digits": spec.digits,
            "point": spec.point,
            "min_lot": spec.min_lot,
            "max_lot": spec.max_lot,
            "lot_step": spec.lot_step,
            "contract_size": spec.contract_size,
        },
    }


@dashboard_app.get("/api/v1/candles")
async def get_candles(symbol: str | None = None, timeframe: str = "M15", count: int = 120):
    settings = get_settings()
    sym = symbol or settings.mt5_symbol
    broker = await get_broker()
    if not await broker.is_connected():
        raise HTTPException(status_code=503, detail="Broker not connected")
    bounded = max(20, min(int(count), 500))
    await _require_expected_demo_server(broker)
    try:
        # Charting may display the last broker OHLC history during a market
        # closure. Trading/strategy callers keep get_candles()'s strict default
        # and still reject bars that are too old for a new decision.
        if isinstance(broker, MT5Broker):
            candles = await broker.get_candles(
                sym, timeframe=timeframe, count=bounded, allow_stale=True
            )
        else:
            # Third-party and test brokers may implement the original
            # three-argument method without the MT5 chart-only freshness flag.
            candles = await broker.get_candles(sym, timeframe=timeframe, count=bounded)
    except BrokerError as exc:
        log.info("Broker %s %s chart history unavailable: %s", sym, timeframe, exc)
        raise HTTPException(
            status_code=503,
            detail=f"Broker {sym} {timeframe} chart history unavailable: {exc}",
        ) from exc
    latest_age_seconds = max(
        0.0, (datetime.now(timezone.utc) - candles[-1].timestamp).total_seconds()
    )
    live_bar_max_age = timeframe_to_minutes(timeframe) * 60 + float(
        get_settings().max_tick_age_seconds
    )
    return {
        "symbol": sym,
        "timeframe": timeframe,
        "latest_candle_at": candles[-1].timestamp.isoformat(),
        "latest_candle_age_seconds": latest_age_seconds,
        "candle_data_stale": latest_age_seconds > live_bar_max_age,
        "candles": [
            {
                "t": c.timestamp.isoformat(),
                "o": c.open,
                "h": c.high,
                "l": c.low,
                "c": c.close,
                "v": c.volume,
            }
            for c in candles
        ],
    }


@dashboard_app.get("/api/v1/positions")
async def get_positions(symbol: str | None = None):
    broker = await get_broker()
    if not await broker.is_connected():
        raise HTTPException(status_code=503, detail="Broker not connected")
    await _require_expected_demo_server(broker)
    positions = await broker.get_positions(symbol)
    return [
        {
            "ticket": p.ticket,
            "symbol": p.symbol,
            "type": p.type,
            "volume": p.volume,
            "price_open": p.price_open,
            "price_current": p.price_current,
            "sl": p.sl,
            "tp": p.tp,
            "profit": p.profit,
            "swap": p.swap,
            "comment": p.comment,
            "time": p.time.isoformat() if p.time else None,
        }
        for p in positions
    ]


@dashboard_app.get("/api/v1/proposals")
async def list_proposals(status: str | None = None, limit: int = 50):
    journal = get_journal()
    proposals = journal.list_proposals(status=status, limit=limit)
    return [_serialize_proposal(p) for p in proposals]


@dashboard_app.get("/api/v1/evaluate")
async def evaluate_market(
    symbol: str | None = None,
    timeframe: str | None = None,
    setup_type: str = "setup",
):
    settings = get_settings()
    sym = symbol or settings.mt5_symbol
    broker = await get_broker()
    if not await broker.is_connected():
        raise HTTPException(status_code=503, detail="Broker not connected")
    await _require_expected_demo_server(broker)
    journal = get_journal()
    engine = DecisionEngine(broker=broker, journal=journal)
    if setup_type.lower() == "both":
        proposals = await engine.evaluate_all(mode="both", symbol=sym, persist=True)
        return {"proposals": [_serialize_proposal(p) for p in proposals]}
    st = SetupType.SCALP if setup_type.lower() == "scalp" else SetupType.SETUP
    proposal = await engine.evaluate_market(setup_type=st, timeframe=timeframe, symbol=sym, persist=True)
    return _serialize_proposal(proposal)


@dashboard_app.post("/api/v1/approve")
async def approve(req: ApproveRequest):
    await _require_safe_demo_writes()
    exec_engine = await get_execution()
    proposal = exec_engine.approve_proposal(req.proposal_id, approved_by=req.approved_by)
    if not proposal:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return _serialize_proposal(proposal)


@dashboard_app.post("/api/v1/reject")
async def reject(req: RejectRequest):
    exec_engine = await get_execution()
    proposal = exec_engine.reject_proposal(req.proposal_id, reason=req.reason, rejected_by=req.rejected_by)
    if not proposal:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return _serialize_proposal(proposal)


@dashboard_app.post("/api/v1/execute")
async def execute(req: ExecuteRequest):
    await _require_safe_demo_writes()
    exec_engine = await get_execution()
    proposal = exec_engine.get_proposal(req.proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail=f"Proposal {req.proposal_id} not found")
    if proposal.status != TradeStatus.APPROVED:
        raise HTTPException(
            status_code=409,
            detail=f"Proposal {req.proposal_id} must be approved before execution (status={proposal.status.value})",
        )
    record = await exec_engine.execute_proposal(proposal=proposal)
    return {
        "trade_id": record.trade_id,
        "proposal_id": record.proposal_id,
        "symbol": record.symbol,
        "direction": record.direction.value,
        "status": record.status.value,
        "entry_price": record.entry_price,
        "stop_loss": record.stop_loss,
        "take_profit": record.take_profit,
        "position_size_lots": record.position_size_lots,
        "broker_order_id": record.broker_order_id,
        "rejection_reason": record.rejection_reason,
    }


@dashboard_app.post("/api/v1/close")
async def close_position(req: CloseRequest):
    await _require_safe_demo_writes()
    exec_engine = await get_execution()
    record = await exec_engine.close_position(req.trade_id, reason=req.reason)
    if not record:
        raise HTTPException(status_code=404, detail="Trade not found or not open")
    return {
        "trade_id": record.trade_id,
        "status": record.status.value,
        "close_price": record.close_price,
        "pnl_usd": record.pnl_usd,
        "exit_reason": record.exit_reason,
    }


@dashboard_app.get("/api/v1/runner/status")
async def runner_status():
    runner = await get_runner()
    status = runner.status.to_dict()
    task = runner._task
    status["running"] = bool(task is not None and not task.done())
    status["stop_requested"] = bool(get_journal().get_state("ai_stop_session", False))
    status["stopping"] = bool(status["running"] and status["stop_requested"])
    session = get_journal().get_state("ai_session_status", {})
    if isinstance(session, dict) and session.get("active") and not status["running"]:
        session.update({
            "active": False,
            "recovered_at": datetime.now(timezone.utc).isoformat(),
            "last_status": "Recovered stale session after dashboard restart",
        })
        get_journal().set_state("ai_session_status", session)
    journal = get_journal()
    session = session if isinstance(session, dict) else {}
    status["session"] = session

    # A news-calendar safety pause is independent of the account-owner pause
    # flag. Surface both accurately so the UI cannot claim entries are active
    # while run_cycle() is deliberately returning before AI evaluation.
    manual_pause = bool(journal.get_state(
        "ai_owner_pause_entries",
        journal.get_state("ai_pause_entries", False),
    ))
    risk_pause_reason = journal.get_state("ai_risk_pause_reason", None)
    calendar_pause = journal.get_state("ai_news_calendar_pause", {})
    calendar_pause = calendar_pause if isinstance(calendar_pause, dict) else {}
    calendar_active = bool(calendar_pause.get("active"))
    calendar_status = journal.get_state("xau_news_calendar_status", {})
    calendar_status = calendar_status if isinstance(calendar_status, dict) else {}
    status["entry_scanning_paused"] = bool(
        manual_pause or risk_pause_reason or calendar_active
    )
    status["entry_scanning_pause_reason"] = (
        calendar_pause.get("reason") if calendar_active else
        risk_pause_reason if risk_pause_reason else
        "Paused by account owner" if manual_pause else None
    )
    status["economic_calendar"] = {
        "status": calendar_status.get("status", "missing"),
        "last_attempt_at": calendar_status.get("last_attempt_at"),
        "last_success_at": calendar_status.get("last_success_at"),
        "event_count": calendar_status.get("event_count", 0),
        "provider_results": calendar_status.get("provider_results", {}),
        "error": calendar_status.get("error"),
        "pause_active": calendar_active,
    }
    status["analysis_cycles"] = int(session.get("analysis_cycles", 0) or 0)
    status["emergency_shutdown"] = bool(
        get_settings().emergency_shutdown or journal.get_state("emergency_shutdown", False)
    )
    return status


@dashboard_app.get("/api/v1/strategy/radar/history")
async def strategy_radar_history(limit: int = 100):
    """Return persisted per-strategy evaluation events for audit and diagnosis."""
    journal = get_journal()
    history = journal.get_state("xau_strategy_brain_evaluation_history", [])
    if not isinstance(history, list):
        history = []
    requested_limit = max(1, min(1500, int(limit)))
    summary = journal.get_state(
        "xau_strategy_brain_evaluation_history_summary", {}
    )
    if not isinstance(summary, dict):
        summary = {}
    candle = journal.get_state("xau_candle_intelligence_state", {})
    candle = candle if isinstance(candle, dict) else {}
    return {
        "symbol": "XAUUSD",
        "retained_events": len(history),
        "returned_events": min(requested_limit, len(history)),
        "retention_limit": 1500,
        "summary": summary,
        "events": history[-requested_limit:],
        "candle_pattern_evaluations": candle.get("pattern_evaluations", []),
        "candle_pattern_evaluation_history": candle.get("pattern_evaluation_history", []),
        "candle_pattern_evaluation_history_counts": candle.get("pattern_evaluation_history_counts", {}),
        "candle_pattern_evaluation_history_rejection_counts": candle.get("pattern_evaluation_history_rejection_counts", {}),
        "candle_pattern_evaluation_counts": candle.get("pattern_evaluation_counts", {}),
        "candle_pattern_rejection_counts": candle.get("pattern_rejection_counts", {}),
        "candle_level_watches": candle.get("level_watches", []),
    }


@dashboard_app.get("/api/v1/market/candle-intelligence")
async def candle_intelligence():
    """Latest persisted book-based XAUUSD market and candlestick interpretation."""
    journal = get_journal()
    report = journal.get_state("xau_candle_intelligence_state", {})
    if not isinstance(report, dict) or not report:
        return {
            "symbol": "XAUUSD",
            "status": "not_scanned",
            "message": "Candle Intelligence has not completed an MT5 candle scan yet.",
            "source": "MT5 broker completed OHLC only",
        }
    return report


@dashboard_app.get("/api/v1/market/candle-intelligence/outcomes")
async def candle_intelligence_outcomes():
    """Shadow outcome statistics for book-based candle candidates, not live P/L."""
    from .candle_intelligence import CANDLE_STRATEGY_CATALOG
    state = get_journal().get_state("xau_strategy_outcomes", {})
    state = state if isinstance(state, dict) else {}
    closed = [
        item for item in state.get("closed", [])
        if isinstance(item, dict) and item.get("strategy_id") in CANDLE_STRATEGY_CATALOG
    ]
    opened = [
        item for item in state.get("open", [])
        if isinstance(item, dict) and item.get("strategy_id") in CANDLE_STRATEGY_CATALOG
    ]
    wins = sum(1 for item in closed if float(item.get("pnl_r") or 0.0) > 0)
    losses = sum(1 for item in closed if float(item.get("pnl_r") or 0.0) < 0)
    return {
        "symbol": "XAUUSD",
        "model": "quote_side_shadow_simulation",
        "open_candidates": len(opened),
        "closed_candidates": len(closed),
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / len(closed), 4) if closed else None,
        "expectancy_r": round(sum(float(item.get("pnl_r") or 0.0) for item in closed) / len(closed), 4) if closed else None,
        "strategy_counts": {
            strategy_id: sum(1 for item in closed if item.get("strategy_id") == strategy_id)
            for strategy_id in CANDLE_STRATEGY_CATALOG
        },
        "limitations": (
            "Simulated quote-side outcomes, not executed trades or realised P/L. "
            "Commission, swap, slippage and outages are not fully modelled."
        ),
    }


@dashboard_app.post("/api/v1/runner/start")
async def runner_start(req: RunnerStartRequest):
    settings = get_settings()
    journal = get_journal()
    market_wait_reason: str | None = None
    spread_wait_reason: str | None = None
    market_spread_points: float | None = None

    # Apply the demo profile before constructing the runner. get_runner()
    # otherwise creates it with auto_execute=False, which skips the profile
    # even though this route later enables autonomous execution.
    if req.auto_execute:
        apply_autonomous_demo_profile(settings)

    # The API process owns exactly one continuous runner. Never start a
    # duplicate task or a second process against the same XAUUSD account.
    existing_runner = _runner
    current_task = existing_runner._task if existing_runner is not None else None
    if current_task is not None and not current_task.done():
        raise HTTPException(status_code=409, detail="Autonomous XAUUSD trading is already running.")

    runner = await get_runner()

    if req.symbols:
        requested_symbols = [symbol.strip().upper() for symbol in req.symbols if symbol and symbol.strip()]
        if any(symbol != "XAUUSD" for symbol in requested_symbols):
            raise HTTPException(status_code=400, detail="BULLIONYX is restricted to XAUUSD only.")

    await _require_safe_demo_writes()

    if req.auto_execute:
        if settings.broker_type != "mt5_demo" or not _autonomous_demo_enabled():
            raise HTTPException(
                status_code=403,
                detail=(
                    "Autonomous execution is available only on the verified MT5 demo account "
                    "with BULLIONYX_ENABLE_AUTONOMOUS_DEMO=true."
                ),
            )
        if settings.allow_live_trading:
            raise HTTPException(status_code=403, detail="ALLOW_LIVE_TRADING must remain false.")
        radar_execution = bool(getattr(settings, "autonomous_strategy_radar_execution", False))
        if not settings.ai_trader_enabled and not radar_execution:
            raise HTTPException(
                status_code=403,
                detail="Enable AI trading or the deterministic Strategy Brain execution profile."
            )
        if settings.require_human_approval:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Unattended autonomous execution requires REQUIRE_HUMAN_APPROVAL=false. "
                    "The current settings still require per-order human approval."
                ),
            )

        # Apply the explicit demo-only deterministic radar profile at the
        # execution boundary: minimum 3R, no daily-loss cutoff, and a separate
        # 10% peak-to-trough drawdown circuit breaker.
        apply_autonomous_demo_profile(settings)

        if journal.get_state("emergency_shutdown", False) or settings.emergency_shutdown:
            raise HTTPException(status_code=409, detail="Emergency shutdown is active; clear it before starting automation.")

        # Re-verify hard demo-account and terminal permissions before arming.
        # Market-data unavailability is a standby state, not a reason to kill
        # the supervisor: the runner will wait and re-check fresh quote + M1
        # data before scanning, position management or any order submission.
        preflight_reason = await runner.execution._demo_write_block_reason()
        if preflight_reason:
            raise HTTPException(status_code=503, detail=f"Autonomous demo preflight failed: {preflight_reason}")

        try:
            account = await runner.broker.get_account()
            if not account.trade_allowed:
                raise RuntimeError("MT5 account trading permission is disabled.")
            terminal = await runner.broker.get_terminal_status()
            if (
                not terminal.get("connected")
                or not terminal.get("trade_allowed")
                or terminal.get("tradeapi_disabled")
            ):
                raise RuntimeError(f"MT5 Algo Trading/API permission is disabled: {terminal}")

            spec = await runner.broker.get_instrument_spec("XAUUSD")
            if not spec.trade_allowed:
                raise RuntimeError("Broker has disabled trading on XAUUSD.")

            market_wait_reason = None
            spread_wait_reason = None
            market_spread_points = None
            try:
                quote = await runner.broker.get_price("XAUUSD")
                if quote.is_stale(settings.max_tick_age_seconds):
                    market_wait_reason = "XAUUSD quote is stale."
                else:
                    market_spread_points = float(quote.spread_points)
                    if market_spread_points > settings.max_spread_points:
                        spread_wait_reason = (
                            f"XAUUSD spread is {market_spread_points:.1f} points; "
                            f"maximum permitted is {settings.max_spread_points:.1f}."
                        )
            except Exception as exc:
                market_wait_reason = (
                    f"Waiting for a fresh XAUUSD quote: {type(exc).__name__}: {exc}"
                )

            if market_wait_reason is None:
                try:
                    await runner.broker.get_candles("XAUUSD", timeframe="M1", count=2)
                except Exception as exc:
                    market_wait_reason = (
                        f"Waiting for fresh XAUUSD M1 data: {type(exc).__name__}: {exc}"
                    )

            # Historical candles may be read while the market is closed. They
            # are context only; the runner separately requires fresh M1 data.
            candle_counts = {}
            for timeframe in ("M5", "M15", "H1", "H4"):
                bars = await runner.broker.get_candles(
                    "XAUUSD", timeframe=timeframe, count=120, allow_stale=True
                )
                candle_counts[timeframe] = len(bars)
                if len(bars) < 60:
                    raise RuntimeError(f"Insufficient {timeframe} broker history: {len(bars)} candles.")

            # Own the shared XAUUSD execution lock before reconciling or
            # modifying any broker position. This prevents a legacy/manual
            # runner from racing the dashboard during startup preflight.
            if not runner.acquire_session_lock():
                raise HTTPException(
                    status_code=409,
                    detail="Another BULLIONYX process already holds the shared XAUUSD session lock.",
                )

            # Reconcile BULLIONYX positions left open after a previous
            # dashboard stop. Do not adopt unrelated/manual positions.
            if market_wait_reason is None:
                await runner.execution.monitor_positions()
            positions = await runner.broker.get_positions("XAUUSD")
            orders = await runner.broker.get_orders("XAUUSD")
            if orders:
                raise RuntimeError(
                    f"{len(orders)} existing XAUUSD pending order(s) detected. Reconcile them in MT5 first."
                )
            open_records = await journal.get_open_trades()
            owned_by_ticket = {
                str(record.broker_position_ticket): record
                for record in open_records
                if record.broker_position_ticket
                and str(record.symbol).upper().replace("/", "").startswith("XAUUSD")
                and record.status == TradeStatus.OPEN
            }
            unmanaged = [
                position for position in positions
                if str(position.ticket) not in owned_by_ticket
            ]
            if unmanaged:
                tickets = ", ".join(str(position.ticket) for position in unmanaged)
                raise RuntimeError(
                    "Unmanaged/manual XAUUSD position(s) detected: "
                    f"{tickets}. Close or reconcile them before enabling autonomous control."
                )
            unprotected = [str(position.ticket) for position in positions if position.sl is None]
            if unprotected:
                raise RuntimeError(
                    "Existing BULLIONYX position(s) lack broker-side stop-loss protection: "
                    + ", ".join(unprotected)
                )

            # Preserve ownership across stop/restart so the AI can continue
            # reviewing its own live trades rather than losing session context.
            tracked = journal.get_state("ai_session_trade_ids", [])
            if not isinstance(tracked, list):
                tracked = []
            for position in positions:
                record = owned_by_ticket.get(str(position.ticket))
                if record and record.trade_id not in tracked:
                    tracked.append(record.trade_id)
            journal.set_state("ai_session_trade_ids", tracked[-200:])

            ai_preflight: dict[str, Any] = (
                {"status": "deterministic_strategy_radar", "provider": "none"}
                if settings.autonomous_strategy_radar_execution
                else {"status": "not_enabled"}
            )
            if settings.ai_trader_enabled and not settings.autonomous_strategy_radar_execution:
                # Do not make startup depend on a second, network-heavy Groq
                # schema/browser-search probe. During provider cooldowns this
                # previously delayed Start for ~65s and then rejected an
                # otherwise safe, verified MT5 demo session. The first real
                # market-analysis request validates provider availability;
                # a Groq error/rate limit produces NO_TRADE and cannot trigger
                # a deterministic/fixed-rule fallback order.
                ai_analyst = runner.decision.ai_analyst
                if not ai_analyst.configured:
                    raise RuntimeError(
                        ai_analyst.pool_configuration_error
                        or "Groq AI is not configured. Set exactly one GROQ_API_KEY and a valid LLM_MODEL."
                    )
                ai_pool = ai_analyst.pool_status()
                ai_preflight = {
                    "status": "provider_check_deferred_to_live_analysis",
                    "provider": "groq",
                    "model": ai_analyst.model,
                    "pool_status": ai_pool,
                }
                record_activity(journal, {
                    "category": "AI_PROVIDER",
                    "title": "Groq network preflight deferred",
                    "message": (
                        "The configured Groq credential/model is present. A separate schema/browser-search "
                        "probe was skipped so provider rate limits cannot prevent the MT5 demo engine from "
                        "starting. The first live analysis validates service availability; provider errors "
                        "or cooldowns must remain NO_TRADE and must never activate a fixed-rule order fallback."
                    ),
                    "status": "deferred",
                    "provider": "groq",
                    "model": ai_analyst.model,
                    "pool_status": ai_pool,
                })

            journal.set_state("ai_owner_pause_entries", False)
            journal.set_state("ai_pause_entries", False)  # legacy compatibility mirror
            journal.set_state("ai_risk_pause_reason", None)
            journal.set_state("ai_runner_error_pause", False)
            record_activity(journal, {
                "category": "AUTONOMOUS_PREFLIGHT",
                "title": "Persistent autonomous XAUUSD preflight passed",
                "message": (
                    f"Verified demo account {account.server}; XAUUSD instrument permissions; "
                    f"broker history={candle_counts}; market_data={'ready' if market_wait_reason is None else 'standby'}; "
                    f"market_wait_reason={market_wait_reason or 'none'}; "
                    f"spread_points={market_spread_points}; spread_entry_block={spread_wait_reason or 'none'}; "
                    f"execution mode={ai_preflight.get('status')}. "
                    "The deterministic Strategy Brain sends fresh active TRIGGERED chart candidates directly "
                    "through MT5 demo execution; Groq is not required for entries. "
                    "Every order still passes live quote, position sizing, spread, slippage, news, duplicate "
                    "execution and deterministic risk checks. The dashboard-owned engine continues until stopped."
                ),
                "status": "passed",
                "symbol": "XAUUSD",
                "server": account.server,
                "candles": candle_counts,
                "open_owned_positions": len(positions),
            })
        except HTTPException:
            runner.release_session_lock()
            raise
        except Exception as exc:
            runner.release_session_lock()
            log.exception("Autonomous XAUUSD preflight failed; engine was not started")
            raise HTTPException(
                status_code=503,
                detail=f"Autonomous XAUUSD preflight failed; engine was not started: {type(exc).__name__}: {exc}",
            ) from exc

    runner.symbols = ["XAUUSD"]
    runner.symbol = "XAUUSD"
    runner.status.symbols = ["XAUUSD"]
    runner.status.symbol = "XAUUSD"
    runner.mode = req.mode.lower()
    runner.auto_execute = bool(req.auto_execute)
    deterministic_radar = bool(
        runner.auto_execute
        and settings.broker_type == "mt5_demo"
        and getattr(settings, "autonomous_strategy_radar_execution", False)
    )
    # Preserve the deterministic radar's one-second target. The dashboard
    # constructs/reuses the runner before this point, so applying the generic
    # request default here must not overwrite the autonomous demo profile.
    runner.poll_seconds = (
        1.0 if deterministic_radar
        else max(1.0, min(60.0, float(req.poll_seconds or 10.0)))
    )
    runner.status.scan_interval_seconds = runner.poll_seconds
    runner.status.auto_execute = runner.auto_execute
    position_limits = (
        max(0, int(settings.max_simultaneous_positions)),
        max(0, int(getattr(settings, "max_positions_per_symbol", 1))),
    )
    finite_position_limits = [limit for limit in position_limits if limit > 0]
    runner.status.max_concurrent_positions = (
        min(finite_position_limits) if finite_position_limits else None
    )

    previous_session = journal.get_state("ai_session_status", {})
    if isinstance(previous_session, dict) and previous_session.get("active"):
        # A dashboard/API restart can leave the journal's last session marked
        # active even though its in-process asyncio task no longer exists.
        previous_session.update({
            "active": False,
            "recovered_at": datetime.now(timezone.utc).isoformat(),
            "last_status": "Recovered stale session after dashboard restart",
        })
        journal.set_state("ai_session_status", previous_session)

    journal.set_state("ai_stop_session", False)
    if not runner.acquire_session_lock():
        runner.auto_execute = False
        raise HTTPException(
            status_code=409,
            detail="Another BULLIONYX process already holds the shared XAUUSD session lock.",
        )

    runner.status.market_data_ready = market_wait_reason is None
    runner.status.waiting_for_market_data = market_wait_reason is not None
    runner.status.market_data_wait_reason = market_wait_reason
    runner.status.market_spread_points = market_spread_points
    runner.status.spread_entry_blocked = spread_wait_reason is not None and market_wait_reason is None
    runner.status.spread_block_reason = spread_wait_reason if market_wait_reason is None else None
    runner.status.last_error = market_wait_reason
    runner.status.broker_connected = await runner.broker.is_connected()
    runner.start_background()
    return {
        **runner.status.to_dict(),
        "running": True,
        "symbol": "XAUUSD",
        "autonomous": bool(req.auto_execute),
        "duration": "until_stopped",
    }


@dashboard_app.post("/api/v1/runner/stop")
async def runner_stop():
    runner = await get_runner()
    journal = get_journal()
    journal.set_state("ai_stop_session", True)
    runner.stop()
    record_activity(journal, {
        "category": "OWNER_CONTROL",
        "title": "Autonomous XAUUSD trading stop requested",
        "message": (
            "The autonomous engine is stopping after its current cycle. It will not submit new entries. "
            "Open trades are not force-closed; their existing broker-side SL/TP remain active. "
            "AI review and trailing management pause until automation is started again."
        ),
        "status": "stopping",
    })
    task = runner._task
    return {
        **runner.status.to_dict(),
        "running": bool(task is not None and not task.done()),
        "stop_requested": True,
        "stopping": bool(task is not None and not task.done()),
        "status": "stopping",
        "positions": "left_open_with_existing_broker_sl_tp",
    }


@dashboard_app.post("/api/v1/runner/cycle")
async def runner_cycle():
    await _require_safe_demo_writes()
    runner = await get_runner()
    result = await runner.run_cycle()
    return {"cycle": result, "runner": runner.status.to_dict()}


@dashboard_app.post("/api/v1/monitor")
async def monitor_positions():
    await _require_safe_demo_writes()
    exec_engine = await get_execution()
    closed = await exec_engine.monitor_positions()
    return {
        "updated_or_closed": [
            {
                "trade_id": r.trade_id,
                "symbol": r.symbol,
                "status": r.status.value,
                "pnl_usd": r.pnl_usd,
                "close_price": r.close_price,
                "exit_reason": r.exit_reason,
            }
            for r in closed
        ]
    }


@dashboard_app.post("/api/v1/kill-switch")
async def toggle_kill_switch(req: KillSwitchRequest):
    global _emergency_shutdown_runtime
    _emergency_shutdown_runtime = bool(req.enabled)
    journal = get_journal()
    journal.set_state("emergency_shutdown", bool(req.enabled))
    if req.enabled and _runner is not None:
        _runner.stop()
    return {"emergency_shutdown": bool(req.enabled)}


@dashboard_app.get("/api/v1/journal")
async def get_journal_entries(limit: int = 100, status: str | None = None):
    journal = get_journal()
    records = await journal.get_all(limit=limit)
    if status:
        records = [r for r in records if r.status.value == status]
    return [
        {
            "trade_id": r.trade_id,
            "proposal_id": r.proposal_id,
            "symbol": r.symbol,
            "direction": r.direction.value,
            "status": r.status.value,
            "entry_price": r.entry_price,
            "stop_loss": r.stop_loss,
            "take_profit": r.take_profit,
            "close_price": r.close_price,
            "pnl_usd": r.pnl_usd,
            "pnl_pips": r.pnl_pips,
            "position_size_lots": r.position_size_lots,
            "risk_amount_usd": r.risk_amount_usd,
            "setup_type": (r.metadata or {}).get("setup_type", "setup"),
            "timeframe": (r.metadata or {}).get("timeframe"),
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "closed_at": r.closed_at.isoformat() if r.closed_at else None,
            "exit_reason": r.exit_reason,
            "rejection_reason": r.rejection_reason,
        }
        for r in records
    ]


@dashboard_app.get("/api/v1/mt5/sync")
async def mt5_sync_status():
    """Read-only status of the last completed MT5 history/position sync."""
    settings = get_settings()
    if settings.broker_type != "mt5_demo":
        raise HTTPException(status_code=404, detail="MT5 history sync is available only for MT5 demo accounts.")
    status = get_journal().get_state("mt5_sync_status", {}) or {}
    return {
        "status": status.get("status", "initializing"),
        "last_success_at": status.get("last_success_at"),
        "history_start": status.get("history_start"),
        "history_end": status.get("history_end"),
        "history_deals_received": status.get("history_deals_received", 0),
        "bulk_history_deals_received": status.get("bulk_history_deals_received", 0),
        "targeted_history_deals_received": status.get("targeted_history_deals_received", 0),
        "deal_rows_upserted": status.get("deal_rows_upserted", 0),
        "persisted_deal_count": status.get("persisted_deal_count", 0),
        "open_positions": status.get("open_positions", 0),
        "open_position_ids": status.get("open_position_ids", []),
        "closed_journal_rows_updated": status.get("closed_journal_rows_updated", 0),
        "closed_positions_imported": status.get("closed_positions_imported", 0),
        "positions_missing_history": status.get("positions_missing_history", []),
        "positions_missing_history_details": status.get("positions_missing_history_details", []),
        "account": status.get("account"),
    }


@dashboard_app.get("/api/v1/strategy-backtest")
async def get_strategy_backtest(
    m1_bars: int = 3000,
    equity: float = 1000.0,
    risk_per_trade_pct: float = 0.25,
    slippage_points: float = 1.0,
    spread_points: float | None = None,
):
    """Read-only isolated historical replay of each deterministic Strategy Brain rule."""
    from .strategy_backtest import run_strategy_brain_backtest

    settings = get_settings()
    broker = await get_broker()
    if not await broker.is_connected():
        raise HTTPException(status_code=503, detail="Broker not connected")
    await _require_expected_demo_server(broker)

    count = max(300, min(int(m1_bars), 5000))
    histories: dict[str, list[Any]] = {}
    errors: dict[str, str] = {}
    counts = {
        "M1": count,
        "M5": 1200,
        "M15": 600,
        "H1": 400,
        "H4": 300,
        "D1": 260,
    }
    for timeframe, candle_count in counts.items():
        try:
            if isinstance(broker, MT5Broker):
                histories[timeframe] = await broker.get_candles(
                    "XAUUSD",
                    timeframe=timeframe,
                    count=candle_count,
                    allow_stale=True,
                )
            else:
                histories[timeframe] = await broker.get_candles(
                    "XAUUSD",
                    timeframe=timeframe,
                    count=candle_count,
                )
        except Exception as exc:
            histories[timeframe] = []
            errors[timeframe] = f"{type(exc).__name__}: {exc}"

    if len(histories.get("M1", [])) < 3:
        raise HTTPException(
            status_code=503,
            detail=f"Insufficient M1 broker history for replay. Errors: {errors}",
        )

    try:
        account_equity = float(equity)
        account = await broker.get_account()
        quote = await broker.get_price("XAUUSD")
        quote_fresh = not quote.is_stale(settings.max_tick_age_seconds)
        if spread_points is not None:
            effective_spread_points = max(0.0, float(spread_points))
            spread_source = "caller_supplied_static_assumption"
        elif quote_fresh:
            effective_spread_points = float(quote.spread_points)
            spread_source = "current_broker_quote_snapshot"
        else:
            effective_spread_points = float(settings.max_spread_points)
            spread_source = "configured_max_spread_fallback_stale_quote"
        spec = await broker.get_instrument_spec("XAUUSD")
        usd_per_unit = (
            float(spec.tick_value / spec.tick_size)
            if spec.tick_value > 0 and spec.tick_size > 0
            else float(spec.contract_size)
        )
        result = run_strategy_brain_backtest(
            histories,
            initial_equity=account_equity,
            risk_per_trade_pct=min(0.25, max(0.01, float(risk_per_trade_pct))),
            max_daily_loss_pct=1.0,
            max_drawdown_pct=2.0,
            spread_points=effective_spread_points,
            point=float(spec.point or 0.01),
            slippage_points=max(0.0, float(slippage_points)),
            contract_size=usd_per_unit,
            min_lot=float(spec.min_lot),
            max_lot=float(spec.max_lot),
            lot_step=float(spec.lot_step),
            commission_per_lot=float(settings.backtest_commission_per_lot),
            max_spread_points=float(settings.max_spread_points),
            leverage=float(account.leverage or 100.0),
            max_total_exposure_pct=10.0,
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    result["broker_snapshot"] = {
        "broker_type": settings.broker_type,
        "server": settings.mt5_server if settings.broker_type == "mt5_demo" else None,
        "spread_points_used_as_static_assumption": effective_spread_points,
        "spread_source": spread_source,
        "latest_quote_fresh": quote_fresh,
        "instrument": {
            "contract_size": float(spec.contract_size),
            "usd_value_per_price_unit_per_lot": usd_per_unit,
            "point": float(spec.point),
            "min_lot": float(spec.min_lot),
            "lot_step": float(spec.lot_step),
            "max_lot": float(spec.max_lot),
        },
    }
    result["data_warnings"] = errors
    return result


@dashboard_app.get("/api/v1/strategy-validation")
async def get_strategy_validation(
    m1_bars: int = 3000,
    equity: float = 1000.0,
    risk_per_trade_pct: float = 0.25,
    slippage_points: float = 1.0,
    spread_points: float | None = None,
    min_oos_trades: int = 30,
    monte_carlo_paths: int = 1000,
    walk_forward_train_hours: float = 24.0,
    walk_forward_test_hours: float = 12.0,
    walk_forward_step_hours: float = 12.0,
):
    """Read-only chronological, out-of-sample and rolling XAUUSD strategy validation."""
    from .strategy_validation import run_strategy_validation

    settings = get_settings()
    broker = await get_broker()
    if not await broker.is_connected():
        raise HTTPException(status_code=503, detail="Broker not connected")
    await _require_expected_demo_server(broker)

    count = max(300, min(int(m1_bars), 5000))
    histories: dict[str, list[Any]] = {}
    errors: dict[str, str] = {}
    counts = {
        "M1": count,
        "M5": 1200,
        "M15": 600,
        "H1": 400,
        "H4": 300,
        "D1": 260,
    }
    for timeframe, candle_count in counts.items():
        try:
            if isinstance(broker, MT5Broker):
                histories[timeframe] = await broker.get_candles(
                    "XAUUSD",
                    timeframe=timeframe,
                    count=candle_count,
                    allow_stale=True,
                )
            else:
                histories[timeframe] = await broker.get_candles(
                    "XAUUSD",
                    timeframe=timeframe,
                    count=candle_count,
                )
        except Exception as exc:
            histories[timeframe] = []
            errors[timeframe] = f"{type(exc).__name__}: {exc}"

    if len(histories.get("M1", [])) < 30:
        raise HTTPException(
            status_code=503,
            detail=f"Insufficient M1 broker history for validation. Errors: {errors}",
        )

    try:
        account_equity = float(equity)
        account = await broker.get_account()
        quote = await broker.get_price("XAUUSD")
        quote_fresh = not quote.is_stale(settings.max_tick_age_seconds)
        if spread_points is not None:
            effective_spread_points = max(0.0, float(spread_points))
            spread_source = "caller_supplied_static_assumption"
        elif quote_fresh:
            effective_spread_points = float(quote.spread_points)
            spread_source = "current_broker_quote_snapshot"
        else:
            effective_spread_points = float(settings.max_spread_points)
            spread_source = "configured_max_spread_fallback_stale_quote"
        spec = await broker.get_instrument_spec("XAUUSD")
        usd_per_unit = (
            float(spec.tick_value / spec.tick_size)
            if spec.tick_value > 0 and spec.tick_size > 0
            else float(spec.contract_size)
        )
        result = run_strategy_validation(
            histories,
            initial_equity=account_equity,
            risk_per_trade_pct=min(0.25, max(0.01, float(risk_per_trade_pct))),
            min_oos_trades=max(1, min(int(min_oos_trades), 500)),
            monte_carlo_paths=max(100, min(int(monte_carlo_paths), 5000)),
            walk_forward_train_hours=float(walk_forward_train_hours),
            walk_forward_test_hours=float(walk_forward_test_hours),
            walk_forward_step_hours=float(walk_forward_step_hours),
            replay_options={
                "max_daily_loss_pct": 1.0,
                "max_drawdown_pct": 2.0,
                "spread_points": effective_spread_points,
                "point": float(spec.point or 0.01),
                "slippage_points": max(0.0, float(slippage_points)),
                "contract_size": usd_per_unit,
                "min_lot": float(spec.min_lot),
                "max_lot": float(spec.max_lot),
                "lot_step": float(spec.lot_step),
                "commission_per_lot": float(settings.backtest_commission_per_lot),
                "max_spread_points": float(settings.max_spread_points),
                "leverage": float(account.leverage or 100.0),
                "max_total_exposure_pct": 10.0,
            },
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    result["broker_snapshot"] = {
        "broker_type": settings.broker_type,
        "server": settings.mt5_server if settings.broker_type == "mt5_demo" else None,
        "spread_points_used_as_static_assumption": effective_spread_points,
        "spread_source": spread_source,
        "latest_quote_fresh": quote_fresh,
        "instrument": {
            "contract_size": float(spec.contract_size),
            "usd_value_per_price_unit_per_lot": usd_per_unit,
            "point": float(spec.point),
            "min_lot": float(spec.min_lot),
            "lot_step": float(spec.lot_step),
            "max_lot": float(spec.max_lot),
        },
    }
    result["data_warnings"] = errors
    return result


@dashboard_app.get("/api/v1/strategy-performance")
async def get_strategy_performance():
    """Read-only strategy catalogue and context-attributed closed-trade outcomes."""
    from .strategy_performance import (
        ATTRIBUTION_MODEL,
        DEFAULT_MIN_SAMPLE_SIZE,
        build_strategy_performance,
    )
    from .strategy_outcomes import summarize_shadow_strategy_outcomes
    from .strategy_brain import CATALOG
    from .candle_intelligence import CANDLE_STRATEGY_CATALOG

    journal = get_journal()
    records = await journal.get_all(limit=5000)
    strategy_rows = build_strategy_performance(
        records,
        min_sample_size=DEFAULT_MIN_SAMPLE_SIZE,
        catalogue=[*CATALOG, *CANDLE_STRATEGY_CATALOG.values()],
    )
    outcome_state = journal.get_state("xau_strategy_outcomes", {})
    outcome_state = outcome_state if isinstance(outcome_state, dict) else {}
    shadow_rows = summarize_shadow_strategy_outcomes(
        outcome_state.get("closed", []),
        min_sample_size=DEFAULT_MIN_SAMPLE_SIZE,
    )
    radar = journal.get_state("xau_strategy_brain_state", {})
    radar = radar if isinstance(radar, dict) else {}
    return {
        "symbol": "XAUUSD",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "attribution_model": ATTRIBUTION_MODEL,
        "attribution_warning": (
            "Context co-occurrence is not causal attribution. A candidate may be present "
            "in analyst evidence without being the sole reason for an executed trade."
        ),
        "minimum_sample_size": DEFAULT_MIN_SAMPLE_SIZE,
        "strategies": strategy_rows,
        "shadow_performance": shadow_rows,
        "candle_intelligence": journal.get_state("xau_candle_intelligence_state", {}),
        "candle_strategy_catalogue": list(CANDLE_STRATEGY_CATALOG.values()),
        "shadow_tracking": {
            "open_candidates": len(outcome_state.get("open", [])),
            "closed_candidates": len(outcome_state.get("closed", [])),
            "updated_at": outcome_state.get("updated_at"),
            "quote_stale": bool(outcome_state.get("tracking_paused_for_stale_quote", False)),
            "model": "quote_side_shadow_simulation",
            "limitations": (
                "Shadow candidates use broker bid/ask quote observations. They are not executed trades "
                "and exclude commission, swap, broker slippage and outages."
            ),
        },
        "radar": {
            "updated_at": radar.get("updated_at"),
            "mode": radar.get("mode"),
            "base_catalogue_size": radar.get("catalogue_size", 26),
            "base_active_rule_count": radar.get("active_rule_count", 0),
            "candle_catalogue_size": len(CANDLE_STRATEGY_CATALOG),
            "candle_active_rule_count": sum(
                1 for item in CANDLE_STRATEGY_CATALOG.values()
                if item.get("status") == "active"
            ),
            "catalogue_size": int(radar.get("catalogue_size", 26)) + len(CANDLE_STRATEGY_CATALOG),
            "active_rule_count": int(radar.get("active_rule_count", 0)) + sum(
                1 for item in CANDLE_STRATEGY_CATALOG.values()
                if item.get("status") == "active"
            ),
            "candidates": radar.get("candidates", []),
            "realized_volatility_regime": radar.get("realized_volatility_regime", {}),
            "data_coverage": radar.get("data_coverage", {}),
            "scanner_health": radar.get("scanner_health", {}),
        },
    }


@dashboard_app.get("/api/v1/performance")
async def get_performance(start: str | None = None, end: str | None = None):
    journal = get_journal()
    sd = datetime.fromisoformat(start) if start else None
    ed = datetime.fromisoformat(end) if end else None
    metrics = await journal.compute_metrics(period_start=sd, period_end=ed)
    return metrics.to_dict()


@dashboard_app.post("/api/v1/backtest")
async def run_backtest(req: BacktestRequest):
    settings = get_settings()
    sym = req.symbol or settings.mt5_symbol
    bt = BacktestEngine(
        symbol=sym,
        timeframe=req.timeframe,
        setup_type=req.setup_type,
        initial_equity=req.equity,
        commission_per_lot=settings.backtest_commission_per_lot,
        slippage_points=settings.backtest_slippage_points,
        spread_points=settings.backtest_spread_points,
    )
    candles = None
    broker = await get_broker()
    if await broker.is_connected():
        await _require_expected_demo_server(broker)
        broker_bars = await broker.get_candles(sym, req.timeframe, count=400)
        if len(broker_bars) >= 130:
            candles = broker_bars

    if req.walk_forward:
        return {
            "symbol": sym,
            "timeframe": req.timeframe,
            "setup_type": req.setup_type,
            "walk_forward": bt.run_walk_forward(candles=candles),
        }
    if req.oos_split is not None:
        res = bt.run_out_of_sample(candles=candles, train_ratio=float(req.oos_split))
        return {
            "symbol": sym,
            "timeframe": req.timeframe,
            "setup_type": req.setup_type,
            "in_sample": res["in_sample"].to_dict(),
            "out_of_sample": res["out_of_sample"].to_dict(),
        }

    metrics = bt.run(start_date=req.start, end_date=req.end, candles=candles)
    return {"symbol": sym, "timeframe": req.timeframe, "setup_type": req.setup_type, **metrics.to_dict()}


def _ai_trade_stats(records) -> dict[str, Any]:
    closed = [r for r in records if r.status == TradeStatus.CLOSED and r.pnl_usd is not None]
    winners = [r for r in closed if float(r.pnl_usd or 0) > 0]
    losers = [r for r in closed if float(r.pnl_usd or 0) < 0]
    net = round(sum(float(r.pnl_usd or 0) for r in closed), 2)
    gross_profit = sum(float(r.pnl_usd or 0) for r in winners)
    gross_loss = abs(sum(float(r.pnl_usd or 0) for r in losers))
    return {
        "closed_trades": len(closed),
        "wins": len(winners),
        "losses": len(losers),
        "breakeven": len(closed) - len(winners) - len(losers),
        "win_rate_pct": round(100 * len(winners) / len(closed), 1) if closed else None,
        "realized_net_pnl_usd": net,
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss else (None if not gross_profit else "infinite"),
        "open_journal_trades": sum(1 for r in records if r.status == TradeStatus.OPEN),
    }


async def _ai_operational_context() -> dict[str, Any]:
    settings = get_settings()
    journal = get_journal()
    analyst = AITradingAnalyst(settings, journal=journal)
    try:
        groq_pool_status = analyst.pool_status()
    except Exception as exc:
        groq_pool_status = {
            "configured": analyst.configured,
            "status_error": f"{type(exc).__name__}: {exc}",
        }
    try:
        records = await journal.get_all(limit=500)
    except Exception:
        records = []
    stats = _ai_trade_stats(records)
    live = {"connected": False, "broker_type": settings.broker_type}
    try:
        broker = await get_broker()
        live["connected"] = await broker.is_connected()
        if live["connected"]:
            await _require_expected_demo_server(broker)
            account = await broker.get_account()
            quote = await broker.get_price("XAUUSD")
            positions = await broker.get_positions("XAUUSD")
            live.update({
                "server": account.server,
                "balance": account.balance,
                "equity": account.equity,
                "free_margin": account.free_margin,
                "trade_allowed": account.trade_allowed,
                "quote": {
                    "bid": quote.bid, "ask": quote.ask, "spread_points": quote.spread_points,
                    "timestamp": quote.timestamp.isoformat(),
                    "stale": quote.is_stale(settings.max_tick_age_seconds),
                },
                "positions": [{
                    "ticket": p.ticket, "direction": p.type, "volume": p.volume,
                    "entry": p.price_open, "current": p.price_current,
                    "sl": p.sl, "tp": p.tp, "floating_pnl": p.profit,
                } for p in positions],
            })
    except Exception as exc:
        live["error"] = f"{type(exc).__name__}: {exc}"
    session = journal.get_state("ai_session_status", {})
    background_runner_alive = bool(
        _runner is not None
        and _runner._task is not None
        and not _runner._task.done()
    )
    if isinstance(session, dict) and session.get("active") and not background_runner_alive:
        session.update({
            "active": False,
            "recovered_at": datetime.now(timezone.utc).isoformat(),
            "last_status": "Recovered stale session after dashboard restart",
        })
        journal.set_state("ai_session_status", session)
    recent_trades = [{
        "trade_id": r.trade_id,
        "symbol": r.symbol,
        "direction": r.direction.value,
        "status": r.status.value,
        "entry_price": r.entry_price,
        "stop_loss": r.stop_loss,
        "take_profit": r.take_profit,
        "close_price": r.close_price,
        "lots": r.position_size_lots,
        "pnl_usd": r.pnl_usd,
        "exit_reason": r.exit_reason,
        "rejection_reason": r.rejection_reason,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "closed_at": r.closed_at.isoformat() if r.closed_at else None,
    } for r in records[:20]]
    activity_log = journal.get_state("ai_activity", [])
    if not isinstance(activity_log, list):
        activity_log = []
    return {
        "at": datetime.now(timezone.utc).isoformat(),
        "instrument": "XAUUSD",
        "ai_enabled": bool(settings.ai_trader_enabled),
        "provider": settings.llm_provider,
        "model": settings.llm_model,
        "llm_configured": bool(analyst.configured),
        "groq_pool": groq_pool_status,
        "preflight": journal.get_state("ai_preflight", {}),
        "session": session,
        "autonomous_runner_running": background_runner_alive,
        "runner_status": _runner.status.to_dict() if _runner is not None else {"running": False},
        "execution_profile": {
            "broker_type": settings.broker_type,
            "allow_live_trading": bool(settings.allow_live_trading),
            "autonomous_demo_enabled": os.getenv("BULLIONYX_ENABLE_AUTONOMOUS_DEMO", "false").strip().lower() in {"1", "true", "yes", "on"},
            "risk_per_trade_pct": float(settings.max_risk_per_trade_pct),
            "minimum_reward_risk_ratio": float(settings.min_risk_reward_ratio),
            "daily_loss_limit_pct": float(settings.max_daily_loss_pct),
            "daily_loss_cutoff_enabled": float(settings.max_daily_loss_pct) > 0,
            "max_drawdown_pct": float(settings.max_drawdown_pct),
            "peak_drawdown_pause_enabled": float(settings.max_drawdown_pct) > 0,
            "risk_reference": (
                "current_mt5_balance"
                if settings.broker_type == "mt5_demo"
                and getattr(settings, "autonomous_strategy_radar_execution", False)
                else "current_equity"
            ),
            "strategy_radar_execution": bool(getattr(settings, "autonomous_strategy_radar_execution", False)),
            "autonomous_demo_risk_profile": str(settings.autonomous_demo_risk_profile),
            "groq_required_for_entries": not bool(getattr(settings, "autonomous_strategy_radar_execution", False)),
            "max_simultaneous_positions": (
                int(settings.max_simultaneous_positions)
                if int(settings.max_simultaneous_positions) > 0 else None
            ),
            "max_positions_per_symbol": (
                int(settings.max_positions_per_symbol)
                if int(settings.max_positions_per_symbol) > 0 else None
            ),
            "position_count_limits": (
                "unlimited"
                if int(settings.max_simultaneous_positions) <= 0
                and int(settings.max_positions_per_symbol) <= 0
                else "limited"
            ),
            "max_total_exposure_pct": (
                None
                if settings.broker_type == "mt5_demo"
                and getattr(settings, "autonomous_strategy_radar_execution", False)
                and str(settings.exposure_mode).lower() == "margin"
                else float(settings.max_total_exposure_pct)
            ),
            "max_free_margin_utilization_pct": (
                float(settings.autonomous_demo_max_free_margin_utilization_pct)
                if settings.broker_type == "mt5_demo"
                and getattr(settings, "autonomous_strategy_radar_execution", False)
                and str(settings.exposure_mode).lower() == "margin"
                else None
            ),
            # Volume is calculated per proposal from the live MT5 balance,
            # stop distance, free margin and broker contract limits. There is
            # deliberately no fixed maximum-lot setting in this profile.
            "max_lot_per_trade": None,
            "lot_sizing_mode": (
                "dynamic_balance_risk_free_margin_and_broker_limits"
                if settings.broker_type == "mt5_demo"
                and getattr(settings, "autonomous_strategy_radar_execution", False)
                else "risk_engine"
            ),
            "preferred_min_lot": (
                float(settings.autonomous_demo_preferred_min_lot)
                if settings.broker_type == "mt5_demo"
                and getattr(settings, "autonomous_strategy_radar_execution", False)
                else None
            ),
            "max_spread_points": float(settings.max_spread_points),
            "max_scalp_spread_points": float(settings.max_scalp_spread_points),
            "mandatory_stop_loss": bool(settings.mandatory_stop_loss),
        },
        "entry_scanning_paused": bool(
            journal.get_state(
                "ai_owner_pause_entries",
                journal.get_state("ai_pause_entries", False),
            )
            or journal.get_state("ai_risk_pause_reason", None)
        ),
        "entry_pause_reason": journal.get_state("ai_risk_pause_reason", None),
        "runner_error_pause": False,
        "emergency_shutdown": bool(settings.emergency_shutdown or journal.get_state("emergency_shutdown", False)),
        "latest_analysis": journal.get_state("ai_latest_analysis", {}),
        "latest_position_review": journal.get_state("ai_latest_position_review", {}),
        "groq_pool": groq_pool_status,
        "news": journal.get_state("ai_news_cache", {}),
        "latest_activity": journal.get_state("ai_last_activity", {}),
        "statistics": stats,
        "recent_trades": recent_trades,
        "activity_log": activity_log[-30:],
        "live": live,
    }


@dashboard_app.get("/ai", response_class=HTMLResponse)
async def ai_trader_console():
    html_path = Path(__file__).parent / "ai_chat.html"
    if not html_path.exists():
        raise HTTPException(status_code=404, detail="AI trader console page is not installed.")
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


@dashboard_app.get("/api/v1/ai/status")
async def ai_trader_status():
    return await _ai_operational_context()


@dashboard_app.get("/api/v1/ai/activity")
async def ai_trader_activity(limit: int = 100):
    journal = get_journal()
    rows = journal.get_state("ai_activity", [])
    if not isinstance(rows, list):
        rows = []
    return {"events": rows[-max(1, min(int(limit), 200)):][::-1]}


@dashboard_app.get("/api/v1/ai/chat/history")
async def ai_chat_history():
    history = get_journal().get_state("ai_chat_history", [])
    return {"messages": history[-60:] if isinstance(history, list) else []}


@dashboard_app.delete("/api/v1/ai/chat/history")
async def clear_ai_chat_history():
    async with _ai_chat_lock:
        get_journal().set_state("ai_chat_history", [])
    return {"cleared": True, "messages": []}


@dashboard_app.post("/api/v1/ai/chat")
async def ai_chat(req: AIChatRequest):
    message = req.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="Message cannot be blank.")
    allowed_context = {"market", "positions", "journal"}
    requested_context = list(dict.fromkeys(
        str(item).strip().lower() for item in req.context_items if str(item).strip()
    ))
    unsupported = sorted(set(requested_context) - allowed_context)
    if unsupported:
        raise HTTPException(status_code=400, detail=f"Unsupported context items: {', '.join(unsupported)}")

    async with _ai_chat_lock:
        journal = get_journal()
        history = journal.get_state("ai_chat_history", [])
        if not isinstance(history, list):
            history = []
        guidance_prefixes = ("advice:", "guidance:", "for future trades:")
        is_guidance = message.lower().startswith(guidance_prefixes)
        if is_guidance:
            guidance_text = message.split(":", 1)[-1].strip()
            if guidance_text:
                guidance = journal.get_state("ai_user_guidance", [])
                if not isinstance(guidance, list):
                    guidance = []
                guidance.append({"at": datetime.now(timezone.utc).isoformat(), "advice": guidance_text[:2000]})
                journal.set_state("ai_user_guidance", guidance[-30:])
                record_activity(journal, {
                    "category": "OWNER_GUIDANCE",
                    "title": "Account-owner strategy guidance received",
                    "message": guidance_text[:1200],
                    "status": "saved_for_future_reviews",
                })

        context = await _ai_operational_context()
        live = context.get("live") or {}
        selected: dict[str, Any] = {}
        if "market" in requested_context:
            selected["market_snapshot"] = {
                "instrument": "XAUUSD",
                "quote": live.get("quote") or {},
                "latest_analysis": context.get("latest_analysis") or {},
            }
        if "positions" in requested_context:
            selected["open_positions"] = (live.get("positions") or [])[:20]
        if "journal" in requested_context:
            selected["recent_trades"] = (context.get("recent_trades") or [])[:10]
            selected["recent_activity"] = (context.get("activity_log") or [])[-12:]
        if selected:
            context["selected_context"] = selected

        analyst = AITradingAnalyst(get_settings(), journal=journal)
        try:
            answer = await analyst.chat(message, history, context)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"AI chat unavailable: {type(exc).__name__}: {exc}") from exc

        history = journal.get_state("ai_chat_history", [])
        if not isinstance(history, list):
            history = []
        now = datetime.now(timezone.utc).isoformat()
        history.extend([
            {"role": "user", "content": message, "at": now},
            {"role": "assistant", "content": answer, "at": now},
        ])
        journal.set_state("ai_chat_history", history[-60:])
        record_activity(journal, {
            "category": "ACCOUNT_OWNER_CHAT",
            "title": "Trader responded to account owner",
            "message": answer[:1000],
            "status": "answered",
            "guidance": is_guidance,
        })
        return {"answer": answer, "at": now, "guidance_saved": is_guidance, "context_items": requested_context}


@dashboard_app.post("/api/v1/ai/control")
async def ai_trader_control(req: AIControlRequest):
    action = req.action.strip().lower()
    journal = get_journal()
    if action == "pause_entries":
        journal.set_state("ai_owner_pause_entries", True)
        journal.set_state("ai_pause_entries", True)  # legacy compatibility mirror
        record_activity(journal, {
            "category": "OWNER_CONTROL", "title": "New entries paused by account owner",
            "message": "Existing positions will continue to be monitored and managed. No new positions will be opened.",
            "status": "paused",
        })
        return {"status": "paused", "position_management": "continues"}
    if action == "resume_entries":
        if journal.get_state("emergency_shutdown", False) or get_settings().emergency_shutdown:
            raise HTTPException(status_code=409, detail="Emergency shutdown is active. Clear it through the dedicated safety procedure before resuming.")
        session = journal.get_state("ai_session_status", {})
        if not isinstance(session, dict) or not session.get("active", False):
            raise HTTPException(status_code=409, detail="No active AI trading session is running. Resume does not start a new session.")
        journal.set_state("ai_owner_pause_entries", False)
        journal.set_state("ai_pause_entries", False)  # legacy compatibility mirror
        journal.set_state("ai_risk_pause_reason", None)
        journal.set_state("ai_runner_error_pause", False)
        record_activity(journal, {
            "category": "OWNER_CONTROL", "title": "New-entry scanning resumed",
            "message": "The active XAUUSD session may evaluate new entries again, subject to every deterministic safety gate.",
            "status": "resumed",
        })
        return {"status": "resumed"}
    if action in {"stop_session", "stop_autotrading"}:
        journal.set_state("ai_stop_session", True)
        if _runner is not None:
            _runner.stop()
        record_activity(journal, {
            "category": "OWNER_CONTROL",
            "title": "Autonomous XAUUSD automation stop requested",
            "message": (
                "The engine is stopping after its current cycle. No new entries will be submitted. "
                "Open positions are left at MT5 with their existing broker-side SL/TP; AI review and "
                "trailing management pause until automation is started again."
            ),
            "status": "stopping",
        })
        return {"status": "stopping", "positions": "left_open_with_existing_broker_sl_tp"}
    if action == "emergency_stop":
        journal.set_state("emergency_shutdown", True)
        if _runner is not None:
            _runner.stop()
        record_activity(journal, {
            "category": "OWNER_CONTROL", "title": "EMERGENCY SHUTDOWN ACTIVATED",
            "message": "New autonomous entries are blocked. The active runner will halt on its next safety check. Review any open MT5 positions directly.",
            "status": "halted",
        })
        return {"status": "emergency_shutdown"}
    raise HTTPException(status_code=400, detail="Supported actions: pause_entries, resume_entries, stop_autotrading, emergency_stop.")


@dashboard_app.websocket("/api/v1/ai/stream")
async def ai_activity_stream(websocket: WebSocket):
    """Push new trader events into the owner's AI chat without polling the journal."""
    await manager.connect(websocket)
    journal = get_journal()
    try:
        existing = journal.get_state("ai_activity", [])
        last_seen = ""
        if isinstance(existing, list) and existing:
            last_seen = str(existing[-1].get("at") or "")
        last_heartbeat = 0.0
        while True:
            rows = journal.get_state("ai_activity", [])
            if not isinstance(rows, list):
                rows = []
            for event in rows:
                if not isinstance(event, dict):
                    continue
                stamp = str(event.get("at") or "")
                if stamp and stamp > last_seen:
                    await websocket.send_json({"type": "activity", "event": event})
                    last_seen = stamp
            now = asyncio.get_running_loop().time()
            if now - last_heartbeat >= 10.0:
                session = journal.get_state("ai_session_status", {})
                await websocket.send_json({
                    "type": "heartbeat",
                    "at": datetime.now(timezone.utc).isoformat(),
                    "session_active": bool(isinstance(session, dict) and session.get("active")),
                    "emergency_shutdown": bool(
                        get_settings().emergency_shutdown
                        or journal.get_state("emergency_shutdown", False)
                    ),
                })
                last_heartbeat = now
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        log.warning("AI activity WebSocket ended: %s", exc)
    finally:
        manager.disconnect(websocket)


@dashboard_app.websocket("/api/v1/stream")
async def stream(websocket: WebSocket):
    settings = get_settings()
    await manager.connect(websocket)
    try:
        while True:
            broker = await get_broker()
            if await broker.is_connected():
                try:
                    sym = settings.mt5_symbol
                    await _require_expected_demo_server(broker)
                    px = await broker.get_price(sym)
                    positions = await broker.get_positions()
                    acc = await broker.get_account()
                    runner = await get_runner()
                    await websocket.send_json({
                        "type": "tick",
                        "price": {
                            "symbol": px.symbol,
                            "bid": px.bid,
                            "ask": px.ask,
                            "mid": px.mid,
                            "spread_price": px.spread_price,
                            "spread_points": px.spread_points,
                            "timestamp": px.timestamp.isoformat(),
                        },
                        "account": {
                            "balance": acc.balance,
                            "equity": acc.equity,
                            "free_margin": acc.free_margin,
                            "margin": acc.margin,
                        },
                        "positions": [
                            {
                                "ticket": p.ticket,
                                "symbol": p.symbol,
                                "type": p.type,
                                "volume": p.volume,
                                "price_open": p.price_open,
                                "price_current": p.price_current,
                                "sl": p.sl,
                                "tp": p.tp,
                                "profit": p.profit,
                            }
                            for p in positions
                        ],
                        "runner": runner.status.to_dict(),
                    })
                except WebSocketDisconnect:
                    raise
                except Exception as exc:
                    log.warning("Dashboard market stream update failed: %s", exc)
                    try:
                        await websocket.send_json({"type": "error", "message": str(exc)})
                    except WebSocketDisconnect:
                        raise
            await asyncio.sleep(2.0)
    except WebSocketDisconnect:
        manager.disconnect(websocket)